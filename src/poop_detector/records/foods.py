"""フードのカロリーの台帳と、AI へのカロリー探しの依頼を管理する。"""

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

from ..errors import InvalidInputError
from ..timezones import local_now
from .barcodes import attach, barcodes_by_food, parse_barcode
from .care import feeding_history
from .database import Database

KCAL_ERROR = "カロリーは30〜700 kcal/100gの範囲で、0.1単位で入力してください"
URL_ERROR = "出典はhttpsのURLで入力してください"
MAX_URL_LENGTH = 500
MAX_NAME_LENGTH = 80
# 失敗したり見つからなかったりした結果を、フードの画面の一覧に残しておく時間（その後は履歴にしまう）。
KEEP_UNFOUND = timedelta(days=1)


@dataclass(frozen=True)
class Food:
    """台帳に載せたフードの名前とカロリー（100 gあたり、0.1 kcal単位の整数）。"""

    id: str
    name: str
    kcal_dk: int
    source_url: str
    barcodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Lookup:
    """AI へのカロリー探しの依頼と、その結果。バーコードでの依頼では name が空になる。"""

    id: str
    name: str
    status: str
    product_name: str
    maker: str
    kcal_dk: int | None
    source_url: str
    note: str
    failure: str | None
    barcode: str = ""
    finished_at: str | None = None
    # 家族が「使わない」とした結果（フードの画面では履歴にしまう）。
    dismissed: bool = False

    @property
    def draft_name(self) -> str:
        """登録名の下書き。バーコードで探したときは、見つかった商品名を使う。"""
        return self.name or self.product_name[:MAX_NAME_LENGTH]

    @property
    def has_draft(self) -> bool:
        """登録の下書きを出せる結果か（商品かカロリーが分かった）。"""
        return self.status == "done" and (self.kcal_dk is not None or bool(self.product_name))


def parse_kcal(value: str) -> int:
    """100 gあたりの kcal（30.0〜700.0、0.1単位）を 0.1 kcal単位の整数にする。"""
    text = value.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9])?", text, re.ASCII):
        raise InvalidInputError(KCAL_ERROR)
    kcal = Decimal(text)
    if not Decimal(30) <= kcal <= Decimal(700):
        raise InvalidInputError(KCAL_ERROR)
    return int(kcal * 10)


def parse_source_url(value: str) -> str:
    """空か、空白・制御文字のない500文字以内の https の URL だけを通す。"""
    text = value
    if not text:
        return ""
    if (
        not text.startswith("https://")
        or len(text) > MAX_URL_LENGTH
        or any(char.isspace() or not char.isprintable() for char in text)
    ):
        raise InvalidInputError(URL_ERROR)
    try:
        parts = urlsplit(text)
        host = parts.hostname
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        raise InvalidInputError(URL_ERROR) from None
    if parts.scheme != "https" or not host or has_userinfo:
        raise InvalidInputError(URL_ERROR)
    return text


def save_food(
    database: Database,
    *,
    name: str,
    kcal_dk: int,
    source_url: str,
    user_id: str,
    food_id: str = "",
    barcode: str = "",
    now: datetime | None = None,
) -> str:
    """フードを登録するか、food_id のフードを書き換える。barcode があれば同時に結び付ける。"""
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME_LENGTH:
        raise InvalidInputError(f"フードの名前は1〜{MAX_NAME_LENGTH}文字で入力してください")
    if not 300 <= kcal_dk <= 7000:
        raise InvalidInputError(KCAL_ERROR)
    source_url = parse_source_url(source_url)
    barcode = parse_barcode(barcode) if barcode else ""
    stamp = (now or local_now()).astimezone(UTC).isoformat()
    try:
        with database.connect() as db:
            food_id = _write_food(db, name, kcal_dk, source_url, user_id, food_id, stamp)
            if barcode:
                attach(db, barcode, food_id)
    except sqlite3.IntegrityError:
        raise InvalidInputError("同じ名前のフードがすでにあります") from None
    return food_id


def _write_food(
    db: sqlite3.Connection,
    name: str,
    kcal_dk: int,
    source_url: str,
    user_id: str,
    food_id: str,
    stamp: str,
) -> str:
    """台帳に書いて ID を返す。使うのをやめた同じ名前のフードがあれば、それを使い直す。"""
    if food_id:
        changed = db.execute(
            "UPDATE foods SET name=?, kcal_dk=?, source_url=? WHERE id=? AND active=1",
            (name, kcal_dk, source_url, food_id),
        ).rowcount
        if not changed:
            raise InvalidInputError("変更するフードが見つかりません")
        return food_id
    stopped = db.execute("SELECT id FROM foods WHERE name=? AND active=0", (name,)).fetchone()
    if stopped is not None:
        db.execute(
            "UPDATE foods SET kcal_dk=?, source_url=?, active=1 WHERE id=?",
            (kcal_dk, source_url, stopped["id"]),
        )
        return str(stopped["id"])
    food_id = uuid4().hex
    db.execute(
        """INSERT INTO foods (id, name, kcal_dk, source_url, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (food_id, name, kcal_dk, source_url, user_id, stamp),
    )
    return food_id


def stop_food(database: Database, food_id: str) -> None:
    with database.connect() as db:
        changed = db.execute("UPDATE foods SET active=0 WHERE id=?", (food_id,)).rowcount
        if not changed:
            raise InvalidInputError("停止するフードが見つかりません")


def active_foods(database: Database) -> list[Food]:
    with database.connect() as db:
        rows = db.execute(
            "SELECT id, name, kcal_dk, source_url FROM foods WHERE active=1 ORDER BY name"
        ).fetchall()
        codes = barcodes_by_food(db)
    return [
        Food(row["id"], row["name"], row["kcal_dk"], row["source_url"], codes.get(row["id"], ()))
        for row in rows
    ]


def kcal_by_name(database: Database) -> dict[str, int]:
    return {food.name: food.kcal_dk for food in active_foods(database)}


def profile_kcal(database: Database, food_id: str | None) -> int | None:
    """使用中のフードのカロリー。止めたフードや未指定は None（フードなしとして扱う）。"""
    if not food_id:
        return None
    with database.connect() as db:
        row = db.execute("SELECT kcal_dk FROM foods WHERE id=? AND active=1", (food_id,)).fetchone()
    return None if row is None else int(row["kcal_dk"])


def request_lookup(
    database: Database,
    name: str,
    user_id: str,
    now: datetime | None = None,
    *,
    barcode: str = "",
) -> str:
    """名前かバーコードでカロリー探しを依頼する。同じ依頼の待ち・実行中があれば、その ID を返す。

    バーコードがあれば、商品は番号で探すので名前は使わない。
    """
    barcode = parse_barcode(barcode) if barcode else ""
    name = "" if barcode else name.strip()
    if not barcode and not 1 <= len(name) <= MAX_NAME_LENGTH:
        raise InvalidInputError(f"フードの名前は1〜{MAX_NAME_LENGTH}文字で入力してください")
    stamp = (now or local_now()).astimezone(UTC).isoformat()
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT id FROM food_lookups
            WHERE name=? AND barcode=? AND status IN ('queued', 'running')""",
            (name, barcode),
        ).fetchone()
        if row is not None:
            return str(row["id"])
        lookup_id = uuid4().hex
        db.execute(
            """INSERT INTO food_lookups (id, name, barcode, status, requested_by, requested_at)
            VALUES (?, ?, ?, 'queued', ?, ?)""",
            (lookup_id, name, barcode, user_id, stamp),
        )
    return lookup_id


def recent_lookups(database: Database, limit: int = 10) -> list[Lookup]:
    with database.connect() as db:
        rows = db.execute(
            "SELECT * FROM food_lookups ORDER BY requested_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()
    return [
        Lookup(
            row["id"],
            row["name"],
            row["status"],
            row["product_name"] or "",
            row["maker"] or "",
            row["kcal_dk"],
            row["source_url"] or "",
            row["note"] or "",
            row["failure"],
            row["barcode"],
            row["finished_at"],
            row["dismissed_at"] is not None,
        )
        for row in rows
    ]


def registered_keys(database: Database) -> tuple[set[str], set[str]]:
    """台帳のフード（止めたものも含む）に結び付いたバーコードと、フードの名前。"""
    with database.connect() as db:
        codes = {str(row["code"]) for row in db.execute("SELECT code FROM food_barcodes")}
        names = {str(row["name"]) for row in db.execute("SELECT name FROM foods")}
    return codes, names


def needs_attention(lookup: Lookup, codes: set[str], names: set[str], now: datetime) -> bool:
    """フードの画面の一覧に出し続ける結果か。False なら「これまでに探した結果」にしまう。

    探している最中と、登録していない下書きは出し続ける。登録したもの（バーコードが台帳に
    結び付いたか、名前が台帳にある）と「使わない」としたものはしまう。失敗や見つからなかった
    結果は、結果が分かるよう KEEP_UNFOUND の間だけ出す。
    """
    if lookup.status in ("queued", "running"):
        return True
    if lookup.dismissed or (lookup.barcode and lookup.barcode in codes):
        return False
    if lookup.name in names or lookup.draft_name in names:
        return False
    if lookup.has_draft:
        return True
    if lookup.finished_at is None:
        return True
    return now - datetime.fromisoformat(lookup.finished_at) < KEEP_UNFOUND


def dismiss_lookup(database: Database, lookup_id: str, now: datetime | None = None) -> bool:
    """終わった依頼を「使わない」とする。探している最中や見つからない依頼なら False。"""
    stamp = (now or local_now()).astimezone(UTC).isoformat()
    with database.connect() as db:
        changed = db.execute(
            # 2回押しても、最初に押した時刻を残す。
            """UPDATE food_lookups SET dismissed_at=coalesce(dismissed_at, ?)
            WHERE id=? AND status IN ('done', 'failed')""",
            (stamp, lookup_id),
        ).rowcount
    return changed > 0


def unregistered_names(database: Database) -> list[str]:
    """給餌の記録にあって台帳にないフードの名前（新しい記録の順）。"""
    registered = kcal_by_name(database)
    return [name for name in feeding_history(database)[2] if name not in registered]


def unmatched_feedings(database: Database) -> list[tuple[str, int]]:
    """台帳の名前と一致せず、カロリーを計算できない給餌の記録の銘柄と件数（新しい記録の順）。

    カロリーを直接書いた記録と量のない記録は、名前を直しても計算が変わらないので数えない。
    """
    registered = kcal_by_name(database)
    with database.connect() as db:
        rows = db.execute(
            """SELECT food, COUNT(*) AS count FROM (
                SELECT food, at FROM care_entries
                WHERE kind='feeding' AND energy_dk IS NULL AND amount_dg IS NOT NULL
                AND deleted_at IS NULL
                UNION ALL
                SELECT mix_food, at FROM care_entries
                WHERE kind='feeding' AND energy_dk IS NULL AND mix_amount_dg IS NOT NULL
                AND deleted_at IS NULL
            ) WHERE food != '' GROUP BY food ORDER BY MAX(at) DESC, food"""
        ).fetchall()
    return [(row["food"], row["count"]) for row in rows if row["food"] not in registered]


def rename_feedings(database: Database, name: str, food_id: str) -> int:
    """銘柄が name の給餌の記録を、使用中のフードの名前にまとめて直し、直した件数を返す。

    混ぜた2つ目のフードの銘柄も直す。削除した記録は書き換えない。
    """
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT name FROM foods WHERE id=? AND active=1", (food_id,)).fetchone()
        if row is None:
            raise InvalidInputError("直す先のフードを選んでください")
        if not name or name == row["name"]:
            raise InvalidInputError("直す銘柄の記録が見つかりません")
        changed = db.execute(
            """UPDATE care_entries SET food=CASE WHEN food=:old THEN :new ELSE food END,
            mix_food=CASE WHEN mix_food=:old THEN :new ELSE mix_food END
            WHERE kind='feeding' AND (food=:old OR mix_food=:old) AND deleted_at IS NULL""",
            {"old": name, "new": row["name"]},
        ).rowcount
    if not changed:
        raise InvalidInputError("直す銘柄の記録が見つかりません")
    return int(changed)
