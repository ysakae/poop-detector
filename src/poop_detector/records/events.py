"""室内画像と評価ラベルをローカル保存する。"""

import builtins
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final, Literal, TypeAlias, TypedDict, cast
from uuid import uuid4

import cv2
import numpy as np

from ..errors import InvalidInputError
from ..frames import Frame
from .database import events_database

# classify で「指定なし（既存の値を保つ）」と None（値を消す）を区別する目印。
_UNSET: Final[Any] = object()
# events.kind。SUSPECTED は差分検知、MANUAL と MISSED は手入力、VIDEO は動画から確定した記録。
EventKind: TypeAlias = Literal["SUSPECTED", "MANUAL", "MISSED", "VIDEO"]
EXCRETION_LOCATIONS = {"tray": "トレー内", "outside": "トレー外"}
OUTSIDE_PEN = "outside_pen"
RECORD_LOCATIONS = {**EXCRETION_LOCATIONS, OUTSIDE_PEN: "サークル外"}
EXCRETION_TYPES = {
    "feces": "うんち",
    "urine": "おしっこ",
    "both": "うんち・おしっこ",
    "unspecified": "種類不明",
}


class EventRow(TypedDict):
    """Store.list が返す1件のイベント。排泄の種類とメモを結合済み。"""

    id: str
    timestamp: str
    kind: EventKind
    score: float | None
    detection_started: str | None
    notified_at: str | None
    processing_ms: float | None
    image: str | None
    feedback: int | None
    acknowledged: int
    actual_start: str | None
    actual_end: str | None
    location: str | None
    excretion_type: str
    note: str


def validate_times(start: str | None, end: str | None) -> None:
    for value in (start, end):
        if value and datetime.fromisoformat(value).utcoffset() is None:
            raise InvalidInputError("時刻にはタイムゾーンが必要です")
    if start and end and datetime.fromisoformat(end) < datetime.fromisoformat(start):
        raise InvalidInputError("完了は開始以降を指定してください")


def _local_midnight(day: date) -> str:
    """ローカル時刻の day の 0 時を、UTC の ISO 8601 にする。"""
    # 時差のない datetime の astimezone はローカル時刻として解釈する。
    return datetime.combine(day, time()).astimezone().astimezone(UTC).isoformat()


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def validate_location(location: str | None, *, manual: bool = False) -> None:
    locations = RECORD_LOCATIONS if manual else EXCRETION_LOCATIONS
    if location and location not in locations:
        raise InvalidInputError("場所の選択を確認してください")


def _has_video_confirmation(db: sqlite3.Connection, event_id: str) -> bool:
    return (
        db.execute("SELECT 1 FROM clip_confirmations WHERE event_id=?", (event_id,)).fetchone()
        is not None
    )


class Store:
    """検知イベント、目視の判定、排泄の記録を events.sqlite3 に保存する。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        (self.root / "events").mkdir(parents=True, exist_ok=True)
        self.database = events_database(self.root)

    @staticmethod
    def encode_reference(frame: Frame) -> bytes:
        ok, image = cv2.imencode(".png", frame)
        if not ok:
            raise OSError("通知済み状態を保存できません")
        return image.tobytes()

    def load_reference(self, signature: str) -> Frame | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT image FROM detection_reference WHERE id=1 AND signature=?", (signature,)
            ).fetchone()
        if row is None:
            return None
        frame = cv2.imdecode(np.frombuffer(row["image"], np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("通知済み状態を読み込めません")
        return frame

    def save_reference(self, frame: Frame, signature: str) -> None:
        image = self.encode_reference(frame)
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO detection_reference VALUES (1,?,?)", (signature, image)
            )

    def connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return self.database.connect()

    def record(
        self,
        frame: Frame,
        score: float,
        detection_started: str | None,
        processing_ms: float,
        reference: Frame | None = None,
        signature: str | None = None,
        *,
        record_details: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> str:
        """差分検知のイベントを画像付きで保存し、ID を返す。

        reference を渡すと、通知済み状態としても保存する（再起動時の復元用）。
        """
        encoded = self.encode_reference(reference) if reference is not None else None
        event_id = uuid4().hex
        image = f"events/{event_id}.jpg"
        if not cv2.imwrite(str(self.root / image), frame):
            raise OSError("イベント画像を保存できません")
        with self.connect() as db:
            db.execute(
                """INSERT INTO events
                (id,timestamp,kind,score,detection_started,processing_ms,image)
                VALUES (?,?,?,?,?,?,?)""",
                (event_id, utcnow(), "SUSPECTED", score, detection_started, processing_ms, image),
            )
            if record_details is not None:
                record_details(db, event_id)
            if encoded is not None:
                db.execute(
                    "INSERT OR REPLACE INTO detection_reference VALUES (1,?,?)",
                    (signature, encoded),
                )
        return event_id

    # 記録の開始。実際の開始がなければ検知の時刻。索引 events_records_by_start と同じ式にする。
    RECORD_START: Final = "julianday(COALESCE(NULLIF(actual_start,''),timestamp))"
    _SELECT: Final = """SELECT e.*,
        COALESCE(l.excretion_type, CASE WHEN e.feedback=1 THEN 'feces'
        ELSE 'unspecified' END) AS excretion_type, COALESCE(l.note,'') AS note
        FROM events e LEFT JOIN excretion_labels l ON e.id=l.event_id"""

    def _rows(self, sql: str, parameters: tuple[object, ...] = ()) -> builtins.list[EventRow]:
        with self.connect() as db:
            return [cast(EventRow, dict(row)) for row in db.execute(sql, parameters)]

    def list(self) -> list[EventRow]:
        return self._rows(f"{self._SELECT} ORDER BY timestamp")

    def get(self, event_id: str) -> EventRow | None:
        """ID の検知・記録を1件だけ読む（なければ None）。形は list の行と同じ。

        確認待ちのサムネイルや記録の詳細は1件ずつ開くので、全件（list）を読んで探さない。
        """
        rows = self._rows(f"{self._SELECT} WHERE e.id = ?", (event_id,))
        return rows[0] if rows else None

    def unlabeled_detections(self) -> builtins.list[EventRow]:
        """ラベルのない差分検知（確認待ちに入りうる検知）だけを時刻順に返す。

        確認待ちの件数はすべての画面と5秒ごとの更新確認で求めるので、使うほど増える
        検知の全件（list）は読まない。
        """
        return self._rows(
            f"{self._SELECT} WHERE e.kind='SUSPECTED' AND e.feedback IS NULL ORDER BY timestamp"
        )

    # 記録の終わり。実際の終わり、なければ実際の開始、なければ検知の時刻。
    RECORD_END: Final = (
        "julianday(COALESCE(NULLIF(actual_end,''),NULLIF(actual_start,''),timestamp))"
    )

    def events_near(
        self, start: datetime, end: datetime, event_id: str | None = None
    ) -> builtins.list[EventRow]:
        """start から end までと時間が重なりうる検知と記録、と event_id の行（時刻順）。

        動画の画面は動画ごとに確定の候補を作るので、全件を読まずに SQL で絞る。正確な比較は
        呼び出し側で行う。SQLite が読めない時差表記（+0900 など）の行は候補に含める。
        """
        sql = (
            f"{self._SELECT} WHERE e.id IS ?"
            f" OR ({self.RECORD_START} <= julianday(?) AND {self.RECORD_END} >= julianday(?))"
            f" OR {self.RECORD_START} IS NULL OR {self.RECORD_END} IS NULL ORDER BY timestamp"
        )
        bounds = (end.astimezone(UTC).isoformat(), start.astimezone(UTC).isoformat())
        return self._rows(sql, (event_id, *bounds))

    # list メソッドと名前が重なるため、組み込みの list は builtins から参照する。
    def records(self) -> builtins.list[EventRow]:
        """排泄と確定した記録を、実際の開始時刻の順に返す。"""
        return sorted(
            [r for r in self.list() if r["feedback"] == 1],
            key=lambda r: datetime.fromisoformat(r["actual_start"] or r["timestamp"]),
        )

    def records_between(self, first: date, last: date) -> builtins.list[EventRow]:
        """ローカル時刻の first から last の日に始まった確定記録を、開始の順に返す。

        records() を期間で絞ったものと同じ。日の境目は actual_start、なければ timestamp で決める。
        """
        # 丸められた深夜と SQLite が読めない時差表記（+0900 など）も候補に含める。
        # それぞれ確定記録の開始時刻の索引で絞り込む。
        sql = (
            f"{self._SELECT} WHERE e.feedback=1"
            f" AND {self.RECORD_START} BETWEEN julianday(?) AND julianday(?)"
            f" UNION ALL {self._SELECT} WHERE e.feedback=1 AND {self.RECORD_START} IS NULL"
        )
        bounds = (_local_midnight(first), _local_midnight(last + timedelta(1)))
        begin, end = map(datetime.fromisoformat, bounds)
        matches = []
        for row in self._rows(sql, bounds):
            start = datetime.fromisoformat(row["actual_start"] or row["timestamp"])
            if begin <= start < end:
                matches.append((start, row))
        matches.sort(key=lambda match: (match[0], match[1]["timestamp"]))
        return [row for _, row in matches]

    def events_between(self, start: datetime, end: datetime) -> builtins.list[EventRow]:
        """start <= 開始 < end の検知と記録（開始は actual_start、なければ timestamp）。

        お留守番や夜の年表は1年分の台帳から数時間分を集めるので、全件を読まずに SQL で絞る。
        SQLite が読めない時差表記（+0900 など）は候補に含め、Python の時刻で比べる。
        """
        sql = (
            f"{self._SELECT} WHERE {self.RECORD_START} >= julianday(?)"
            f" AND {self.RECORD_START} < julianday(?)"
            f" UNION ALL {self._SELECT} WHERE {self.RECORD_START} IS NULL"
        )
        bounds = (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())
        matches = []
        for row in self._rows(sql, bounds):
            at = datetime.fromisoformat(row["actual_start"] or row["timestamp"])
            if start <= at < end:
                matches.append(row)
        return sorted(matches, key=lambda row: row["timestamp"])

    def latest_records(self, limit: int) -> builtins.list[EventRow]:
        """開始の新しい確定記録を limit 件まで、records() と同じく開始の古い順に返す。"""
        # 固定の SQL の断片だけを組み合わせ、値はプレースホルダーで渡す。
        sql = (
            f"{self._SELECT} WHERE e.feedback=1"
            f" ORDER BY {self.RECORD_START} DESC, e.timestamp DESC LIMIT ?"
        )
        return builtins.list(reversed(self._rows(sql, (max(0, limit),))))

    def last_record(self, excretion_types: tuple[str, ...], until: datetime) -> EventRow | None:
        """種類が excretion_types のどれかで、until までに始まった最新の確定記録。"""
        marks = ",".join("?" * len(excretion_types))
        # 固定の SQL の断片とプレースホルダーの数だけを組み合わせ、値はプレースホルダーで渡す。
        sql = (
            f"{self._SELECT} WHERE e.feedback=1 AND {self.RECORD_START} <= julianday(?)"
            f" AND COALESCE(l.excretion_type, 'feces') IN ({marks})"
            f" ORDER BY {self.RECORD_START} DESC, e.timestamp DESC LIMIT 1"
        )
        rows = self._rows(sql, (until.astimezone(UTC).isoformat(), *excretion_types))
        return rows[0] if rows else None

    def editable_locations(self, row: EventRow | None) -> dict[str, str]:
        """動画に関連付けていない手入力の記録ではサークル外を選べる。"""
        if row and row["kind"] in ("MANUAL", "MISSED"):
            with self.connect() as db:
                if not _has_video_confirmation(db, row["id"]):
                    return RECORD_LOCATIONS
        return EXCRETION_LOCATIONS

    def classify(
        self,
        event_id: str,
        label: str,
        start: str | None = _UNSET,
        end: str | None = _UNSET,
        note: str = _UNSET,
        *,
        location: str | None = None,
    ) -> None:
        """目視の判定を保存する。start・end・note を省くと既存の値を保ち、location の空文字は消去。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.classify_in(db, event_id, label, start, end, note, location=location)

    @staticmethod
    def classify_in(
        db: sqlite3.Connection,
        event_id: str,
        label: str,
        start: str | None = _UNSET,
        end: str | None = _UNSET,
        note: str = _UNSET,
        *,
        location: str | None = None,
    ) -> None:
        """呼び出し側のトランザクション内で目視の判定を保存する。"""
        if label not in (*EXCRETION_TYPES, "false", "unknown"):
            raise InvalidInputError("種類が不正です")
        row = db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            raise InvalidInputError("記録が見つかりません")
        previous = db.execute(
            "SELECT note FROM excretion_labels WHERE event_id=?", (event_id,)
        ).fetchone()
        start = row["actual_start"] if start is _UNSET else start
        end = row["actual_end"] if end is _UNSET else end
        note = (previous["note"] if previous else "") if note is _UNSET else note
        validate_times(start, end)
        if not isinstance(note, str) or len(note) > 2000:
            raise InvalidInputError("メモは2000文字以内にしてください")
        if row["kind"] in ("MANUAL", "MISSED") and (label in ("false", "unknown") or not start):
            raise InvalidInputError("手動・見逃し記録には種類と開始時刻が必要です")
        if row["kind"] == "VIDEO" and label == "false":
            raise InvalidInputError("動画からの記録を取り消す場合は保留を選択してください")
        feedback = 0 if label == "false" else None if label == "unknown" else 1
        excretion_type = label if label in EXCRETION_TYPES else "unspecified"
        validate_location(location, manual=row["kind"] in ("MANUAL", "MISSED"))
        location = row["location"] if location is None else location or None
        kind = row["kind"]
        if location == OUTSIDE_PEN:
            if _has_video_confirmation(db, event_id):
                raise InvalidInputError("動画に関連付けた記録はサークル外に変更できません")
            kind = "MANUAL"
        db.execute(
            "UPDATE events SET feedback=?,actual_start=?,actual_end=?,location=?,kind=? WHERE id=?",
            (feedback, start, end, location if feedback == 1 else None, kind, event_id),
        )
        db.execute(
            "INSERT OR REPLACE INTO excretion_labels VALUES (?,?,?)",
            (event_id, excretion_type, note),
        )

    def add_excretion(
        self,
        excretion_type: str,
        start: str,
        end: str | None = None,
        note: str = "",
        missed: bool = False,
        *,
        location: str | None = None,
    ) -> str:
        if not start:
            raise InvalidInputError("種類と開始時刻が必要です")
        with self.connect() as db:
            return self._insert_excretion(
                db,
                excretion_type,
                "MISSED" if missed and location != OUTSIDE_PEN else "MANUAL",
                start,
                start,
                end,
                note,
                location=location,
            )

    @staticmethod
    def _insert_excretion(
        db: sqlite3.Connection,
        excretion_type: str,
        kind: EventKind,
        timestamp: str,
        start: str | None,
        end: str | None,
        note: str,
        *,
        location: str | None = None,
    ) -> str:
        if excretion_type not in EXCRETION_TYPES:
            raise InvalidInputError("うんち・おしっこの種類を指定してください")
        validate_times(timestamp, None)
        validate_times(start, end)
        if not isinstance(note, str) or len(note) > 2000:
            raise InvalidInputError("メモは2000文字以内にしてください")
        validate_location(location, manual=kind == "MANUAL")
        event_id = uuid4().hex
        db.execute(
            """INSERT INTO events (id,timestamp,kind,feedback,actual_start,actual_end,location)
            VALUES (?,?,?,?,?,?,?)""",
            (event_id, timestamp, kind, 1, start, end, location or None),
        )
        db.execute("INSERT INTO excretion_labels VALUES (?,?,?)", (event_id, excretion_type, note))
        return event_id

    def update(self, event_id: str, **values: object) -> None:
        allowed = {"feedback", "acknowledged", "notified_at", "actual_start", "actual_end"}
        if not values.keys() <= allowed:
            raise ValueError("更新項目が不正です")
        with self.connect() as db:
            # 列名は上の allowed で許可したものだけ。値はプレースホルダーで渡す。
            cursor = db.execute(
                "UPDATE events SET " + ",".join(f"{k}=?" for k in values) + " WHERE id=?",  # noqa: S608
                (*values.values(), event_id),
            )
            if cursor.rowcount != 1:
                raise InvalidInputError("イベントが見つかりません")

    def metrics(self) -> dict[str, Any]:
        """目視の判定から Precision・Recall・通知の遅れなどを集計する。"""
        rows = self.list()
        confirmed = [r for r in rows if r["feedback"] == 1]
        detections = [r for r in rows if r["kind"] == "SUSPECTED"]
        tp = sum(r["feedback"] == 1 for r in detections)
        fp = sum(r["feedback"] == 0 for r in detections)
        missed = sum(r["kind"] == "MISSED" for r in rows)
        daily: dict[str, int] = {}
        delays: dict[str, list[float]] = {"start_delay_seconds": [], "end_delay_seconds": []}
        for row in detections:
            if row["feedback"] == 0:
                date = row["timestamp"][:10]
                daily[date] = daily.get(date, 0) + 1
            notified_at = row["notified_at"]
            if row["feedback"] == 1 and notified_at:
                for actual, key in [
                    (row["actual_start"], "start_delay_seconds"),
                    (row["actual_end"], "end_delay_seconds"),
                ]:
                    if actual:
                        delays[key].append(
                            (
                                datetime.fromisoformat(notified_at) - datetime.fromisoformat(actual)
                            ).total_seconds()
                        )
        return {
            "excretion_counts": {
                "feces": sum(r["excretion_type"] in ("feces", "both") for r in confirmed),
                "urine": sum(r["excretion_type"] in ("urine", "both") for r in confirmed),
                "unknown": sum(r["excretion_type"] == "unspecified" for r in confirmed),
            },
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + missed) if tp + missed else None,
            "true_positive": tp,
            "false_positive": fp,
            "missed": missed,
            "unlabeled": sum(r["feedback"] is None for r in detections),
            "false_positives_by_day_utc": daily,
            **delays,
        }
