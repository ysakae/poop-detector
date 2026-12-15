"""フードのバーコード（JAN）の台帳。容量違いの袋は番号が違うので、1つのフードに複数を結び付ける。"""

import re
import sqlite3
import unicodedata
from datetime import UTC

from ..errors import InvalidInputError
from ..timezones import local_now
from .database import Database

BARCODE_ERROR = "バーコードの番号（8桁か13桁）を確かめて、もう一度入力してください"


def parse_barcode(value: str) -> str:
    """JAN・EAN（8桁・13桁）か UPC-A（12桁）の番号を確かめる。UPC-A は先頭に 0 を足してそろえる。"""
    digits = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", value))
    if not re.fullmatch(r"[0-9]{8}|[0-9]{12,13}", digits) or not int(digits):
        raise InvalidInputError(BARCODE_ERROR)
    # 最後の1桁は、ほかの桁から決まる検査用の数字。右から交互に 1 と 3 を掛けて足すと10の倍数になる。
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(reversed(digits)))
    if total % 10:
        raise InvalidInputError(BARCODE_ERROR)
    return digits.zfill(13) if len(digits) == 12 else digits


def attach(db: sqlite3.Connection, code: str, food_id: str) -> None:
    """呼び出し側のトランザクションの中で結び付ける。使っていないフードの番号は付け替える。"""
    owner = db.execute(
        """SELECT f.name FROM food_barcodes b JOIN foods f ON f.id = b.food_id
        WHERE b.code=? AND f.active=1 AND f.id != ?""",
        (code, food_id),
    ).fetchone()
    if owner is not None:
        raise InvalidInputError(f"このバーコードは「{owner['name']}」に登録済みです")
    db.execute(
        """INSERT INTO food_barcodes (code, food_id, created_at) VALUES (?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET food_id=excluded.food_id""",
        (code, food_id, local_now().astimezone(UTC).isoformat()),
    )


def link_barcode(database: Database, code: str, food_id: str) -> None:
    """登録済みのフードに、番号を足す。"""
    code = parse_barcode(code)
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM foods WHERE id=? AND active=1", (food_id,)).fetchone():
            raise InvalidInputError("バーコードを追加するフードを選んでください")
        attach(db, code, food_id)


def unlink_barcode(database: Database, code: str) -> None:
    code = parse_barcode(code)
    with database.connect() as db:
        if not db.execute("DELETE FROM food_barcodes WHERE code=?", (code,)).rowcount:
            raise InvalidInputError("外すバーコードが見つかりません")


def food_of(database: Database, code: str) -> str | None:
    """番号に結び付いた、使用中のフードの ID。"""
    with database.connect() as db:
        row = db.execute(
            """SELECT f.id FROM food_barcodes b JOIN foods f ON f.id = b.food_id
            WHERE b.code=? AND f.active=1""",
            (code,),
        ).fetchone()
    return None if row is None else str(row["id"])


def barcodes_by_food(db: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    found: dict[str, tuple[str, ...]] = {}
    for row in db.execute("SELECT food_id, code FROM food_barcodes ORDER BY code"):
        found[row["food_id"]] = (*found.get(row["food_id"], ()), row["code"])
    return found
