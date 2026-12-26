"""シートの汚れの積み重なりを記録し、前回の交換からの使用の度合いを求める。"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, TypeAlias

from .database import Database
from .events import utcnow

# event: 排泄候補を記録した、settled: 清掃・乾燥で通知済み状態を更新した。
WearKind: TypeAlias = Literal["event", "settled"]

# 汚れの割合は、この時間続いた値だけを使う。朝の光や露出の切り替えで、通知済み状態が
# 空の基準と一時的に大きく違って見える（運用の記録で 0.01 前後から 0.74 に跳ね、
# 数秒〜数分で戻った）。汚れは自然には消えないので、続かない増加は汚れとみなさない。
STEADY_WINDOW = timedelta(minutes=30)

# 同じ種類の確定記録の開始がこの時間以内なら、同じ排泄を別々に確定したもの（動画と差分検知など）
# とみなして1回と数える。運用の記録では、重複は23秒以内、別の排泄らしい組は41秒以上だった。
SAME_EXCRETION_WINDOW = timedelta(seconds=30)

# シートを汚した回数に数える記録の SQL。確定記録（場所が未入力のものを含む）と、まだ判定して
# いない（保留を含む）差分検知の候補を数え、トレーの外の確定記録と誤検知の候補は数えない。
# 開始の式は Store.RECORD_START と同じにする（tests/test_sheet_wear.py で確かめる）。
# julianday はミリ秒より細かい差を丸めるので、SQL では広めに絞り、境目は Python で比べる。
_COUNTED_SQL: Final = """SELECT actual_start, timestamp, feedback, excretion_type
    FROM events LEFT JOIN excretion_labels ON event_id = id
    WHERE ((feedback=1 AND COALESCE(location,'') NOT IN ('outside','outside_pen'))
        OR (kind='SUSPECTED' AND feedback IS NULL))
    AND (julianday(COALESCE(NULLIF(actual_start,''),timestamp)) >= julianday(?)
        OR julianday(COALESCE(NULLIF(actual_start,''),timestamp)) IS NULL)"""


@dataclass(frozen=True)
class SheetWear:
    """前回の交換からの排泄の回数と、いまの汚れの割合（監視範囲に占める差分画素の割合）。

    events はトレー内の確定記録（同じ排泄の重複は1回）と、まだ判定していない差分検知の候補の合計。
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
        """直近に記録されたシート交換からの使用の度合い。

        交換の記録がなければ、監視が初めて汚れを測ってからを数える。測定は id の順が時刻の順
        （steady_ratio の前提）なので、新しい順にたどり、要る範囲を過ぎたら読むのをやめる。
        ホームは画面を開くたびに数えるので、1年分の測定を全件読まない。
        """
        with self.database.connect() as db:
            first = db.execute("SELECT at FROM sheet_wear ORDER BY id LIMIT 1").fetchone()
            care = db.execute(
                "SELECT MAX(at) FROM care_entries WHERE kind = 'sheet' AND deleted_at IS NULL"
            ).fetchone()[0]
            since = datetime.fromisoformat(care) if care else None
            start = since or (datetime.fromisoformat(first["at"]) if first else None)
            events = _count_records(db, start) if start is not None else 0
            last_notice = db.execute(
                "SELECT at FROM sheet_wear WHERE kind = 'notified' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            measurements = _recent_measurements(db, since)
        notified = last_notice is not None and (
            since is None or datetime.fromisoformat(last_notice["at"]) > since
        )
        if since is not None:
            # 交換した時点のシートは汚れていないとみなす。
            measurements.insert(0, (since, 0.0))
        return SheetWear(
            since=since,
            events=events,
            ratio=steady_ratio(measurements),
            notified=notified,
            measured=first is not None,
        )


def _recent_measurements(
    db: sqlite3.Connection, since: datetime | None
) -> list[tuple[datetime, float]]:
    """steady_ratio に要る測定（since より後で、窓の始まりに効いていた値から）を時刻の順に。"""
    found: list[tuple[datetime, float]] = []
    window_start: datetime | None = None
    # 旧バージョンの自動リセットは当時の表示と同じく汚れを 0 として扱う。
    for row in db.execute(
        "SELECT at, ratio FROM sheet_wear WHERE kind != 'notified' ORDER BY id DESC"
    ):
        at = datetime.fromisoformat(row["at"])
        if since is not None and at <= since:
            break
        found.append((at, row["ratio"] or 0.0))
        if window_start is None:
            window_start = at - STEADY_WINDOW
        if at <= window_start:
            break
    found.reverse()
    return found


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


def _count_records(db: sqlite3.Connection, start: datetime) -> int:
    """start より後に始まった、シートを汚した排泄の数。同じ排泄の確定記録は1回と数える。

    開始は実際の開始、なければ検知の時刻。SQLite が読めない時差表記の行も Python で比べる。
    """
    rows = db.execute(_COUNTED_SQL, (start.isoformat(),)).fetchall()
    candidates = 0
    confirmed: list[tuple[datetime, str | None]] = []
    for row in rows:
        at = datetime.fromisoformat(row["actual_start"] or row["timestamp"])
        if at <= start:
            continue
        if row["feedback"] == 1:
            confirmed.append((at, row["excretion_type"]))
        else:
            # 種類の分からない候補は、どの排泄と同じか決められないので、そのまま数える。
            candidates += 1
    return candidates + _count_excretions(confirmed)


def _count_excretions(records: list[tuple[datetime, str | None]]) -> int:
    """確定記録の（開始, 種類）から、同じ排泄の重複を除いた回数を求める。

    時間は、まとまりの最初の記録から測る。続けてつなぐと、別の排泄までまとめてしまうため。
    """
    groups: list[tuple[datetime, set[str]]] = []
    for at, kind in sorted(records, key=lambda record: record[0]):
        # 「両方」と「種類不明」は、うんち・おしっこのどちらの記録とも重なりうる。
        kinds = {kind} if kind in ("feces", "urine") else {"feces", "urine"}
        for first, known in groups:
            if at - first <= SAME_EXCRETION_WINDOW and known & kinds:
                known.update(kinds)
                break
        else:
            groups.append((at, kinds))
    return len(groups)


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
