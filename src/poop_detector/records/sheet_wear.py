"""シートの汚れの積み重なりを記録し、前回の交換からの使用の度合いを求める。"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, TypeAlias

from .database import Database
from .events import utcnow

# event: 排泄候補を記録した、settled: 清掃・乾燥で通知済み状態を更新した。
WearKind: TypeAlias = Literal["event", "settled"]

# シートを汚した回数に数える記録の SQL。確定記録（場所が未入力のものを含む）と、まだ判定して
# いない（保留を含む）差分検知の候補を数え、トレーの外の確定記録と誤検知の候補は数えない。
# 開始の式は Store.RECORD_START と同じにする（tests/test_sheet_wear.py で確かめる）。
# julianday はミリ秒より細かい差を丸めるので、SQL では広めに絞り、境目は Python で比べる。
_COUNTED_SQL: Final = """SELECT actual_start, timestamp FROM events
    WHERE ((feedback=1 AND COALESCE(location,'') NOT IN ('outside','outside_pen'))
        OR (kind='SUSPECTED' AND feedback IS NULL))
    AND (julianday(COALESCE(NULLIF(actual_start,''),timestamp)) >= julianday(?)
        OR julianday(COALESCE(NULLIF(actual_start,''),timestamp)) IS NULL)"""


@dataclass(frozen=True)
class SheetWear:
    """前回の交換からの排泄の回数と、いまの汚れの割合（監視範囲に占める差分画素の割合）。

    events はトレー内の確定記録と、まだ判定していない差分検知の候補の合計。
    ratio は汚れの面積の目安で、確率でも尿の量でもない。
    """

    since: datetime | None
    events: int
    ratio: float
    notified: bool
    # 監視が一度でも汚れを測ったか（測っていなければ画面に出さない）。
    measured: bool = False

    def due(self, max_events: int, max_ratio: float) -> bool:
        """回数か汚れの割合が上限に達したか。上限が 0 の目安は使わない。"""
        by_events = max_events > 0 and self.events >= max_events
        by_ratio = max_ratio > 0 and self.ratio >= max_ratio
        return by_events or by_ratio


class SheetWearLog:
    """sheet_wear テーブルの台帳。シート交換のお世話の記録（care_entries）から数える。"""

    def __init__(self, database: Database) -> None:
        self.database = database

    def record(self, signature: str, ratio: float, kind: WearKind) -> None:
        with self.database.connect() as db:
            _insert(db, signature, kind, min(max(ratio, 0.0), 1.0))

    def mark_notified(self) -> None:
        """前回の交換から、交換どきを知らせたことを残す（同じ交換の間に繰り返さない）。"""
        with self.database.connect() as db:
            last = db.execute(
                "SELECT scene_signature FROM sheet_wear ORDER BY id DESC LIMIT 1"
            ).fetchone()
            _insert(db, last["scene_signature"] if last else None, "notified", None)

    def status(self) -> SheetWear:
        """直近に記録されたシート交換からの使用の度合い。

        交換の記録がなければ、監視が初めて汚れを測ってからを数える。
        """
        with self.database.connect() as db:
            rows = db.execute("SELECT at, kind, ratio FROM sheet_wear ORDER BY id").fetchall()
            care = db.execute(
                "SELECT MAX(at) FROM care_entries WHERE kind = 'sheet' AND deleted_at IS NULL"
            ).fetchone()[0]
            since = datetime.fromisoformat(care) if care else None
            start = since or (datetime.fromisoformat(rows[0]["at"]) if rows else None)
            events = _count_records(db, start) if start is not None else 0
        measured = bool(rows)
        if since is not None:
            rows = [row for row in rows if datetime.fromisoformat(row["at"]) > since]
        # 旧バージョンの自動リセットは当時の表示と同じく汚れを 0 として扱う。
        ratios = [row["ratio"] or 0.0 for row in rows if row["kind"] != "notified"]
        return SheetWear(
            since=since,
            events=events,
            ratio=ratios[-1] if ratios else 0.0,
            notified=any(row["kind"] == "notified" for row in rows),
            measured=measured,
        )


def _count_records(db: sqlite3.Connection, start: datetime) -> int:
    """start より後に始まった、シートを汚した記録の数。

    開始は実際の開始、なければ検知の時刻。SQLite が読めない時差表記の行も Python で比べる。
    """
    rows = db.execute(_COUNTED_SQL, (start.isoformat(),)).fetchall()
    return sum(
        datetime.fromisoformat(row["actual_start"] or row["timestamp"]) > start for row in rows
    )


def _insert(
    db: sqlite3.Connection,
    signature: str | None,
    kind: str,
    ratio: float | None,
) -> None:
    db.execute(
        "INSERT INTO sheet_wear (at, scene_signature, kind, ratio) VALUES (?, ?, ?, ?)",
        (utcnow(), signature, kind, ratio),
    )
