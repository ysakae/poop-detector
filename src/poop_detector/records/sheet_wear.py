"""シートの汚れの積み重なりを記録し、前回の交換からの使用の度合いを求める。"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, TypeAlias

from .database import Database
from .events import utcnow

# event: 排泄候補を記録した、settled: 清掃・乾燥で通知済み状態を更新した。
WearKind: TypeAlias = Literal["event", "settled"]

# 汚れの割合は、この時間続いた値だけを使う。朝の光や露出の切り替えで、通知済み状態が
# 空の基準と一時的に大きく違って見える（運用の記録で 0.01 前後から 0.74 に跳ね、
# 数秒〜数分で戻った）。汚れは自然には消えないので、続かない増加は汚れとみなさない。
STEADY_WINDOW = timedelta(minutes=30)


@dataclass(frozen=True)
class SheetWear:
    """前回の交換からの排泄の回数と、いまの汚れの割合（監視範囲に占める差分画素の割合）。

    ratio は汚れの面積の目安で、確率でも尿の量でもない。直近の STEADY_WINDOW の間に
    効いていた測定値のうち、いちばん低い値を使う（steady_ratio）。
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
        """直近に記録されたシート交換からの使用の度合い。"""
        with self.database.connect() as db:
            rows = db.execute("SELECT at, kind, ratio FROM sheet_wear ORDER BY id").fetchall()
            care = db.execute(
                "SELECT MAX(at) FROM care_entries WHERE kind = 'sheet' AND deleted_at IS NULL"
            ).fetchone()[0]
        measured = bool(rows)
        since = datetime.fromisoformat(care) if care else None
        if since is not None:
            rows = [row for row in rows if datetime.fromisoformat(row["at"]) > since]
        # 旧バージョンの自動リセットは当時の表示と同じく汚れを 0 として扱う。
        measurements = [
            (datetime.fromisoformat(row["at"]), row["ratio"] or 0.0)
            for row in rows
            if row["kind"] != "notified"
        ]
        if since is not None:
            # 交換した時点のシートは汚れていないとみなす。
            measurements.insert(0, (since, 0.0))
        return SheetWear(
            since=since,
            events=sum(row["kind"] == "event" for row in rows),
            ratio=steady_ratio(measurements),
            notified=any(row["kind"] == "notified" for row in rows),
            measured=measured,
        )


def steady_ratio(measurements: list[tuple[datetime, float]]) -> float:
    """最後の測定から STEADY_WINDOW さかのぼる間に効いていた値のうち、いちばん低い値。

    窓の始まりより前の最後の値も、窓の始まりの時点で効いていた値として含める。
    測定がまばらでも、窓の中の1回だけの跳ね上がりを汚れとみなさないため。
    measurements は時刻の順に並んでいること。
    """
    if not measurements:
        return 0.0
    start = measurements[-1][0] - STEADY_WINDOW
    in_effect = 0
    for index, (at, _) in enumerate(measurements):
        if at <= start:
            in_effect = index
    return min(ratio for _, ratio in measurements[in_effect:])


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
