"""犬の睡眠の記録（sleep_minutes・sleep_detection_hours テーブル）の読み書き。"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, get_args

from ..records.database import Database

SleepState = Literal["asleep", "awake", "absent", "unknown"]


@dataclass(frozen=True)
class MinuteRecord:
    """1分間の状態。minute はタイムゾーン付きで、分の始まり。"""

    minute: datetime
    state: SleepState
    observed_seconds: float


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# 時差の切り替え（夏時間）は UTC の15分の区切りで起きる（30分・45分ずれる地域を含む）。
_OFFSET_STEP = timedelta(minutes=15)


def _offset_minutes(value: datetime) -> int:
    offset = value.astimezone().utcoffset()
    return round(offset.total_seconds() / 60) if offset is not None else 0


def _offset_segments(start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime, int]]:
    """[start, end) を、プロセスのタイムゾーンの時差（分）が一定の区間に分ける。"""
    begin = start.astimezone(UTC)
    current = _offset_minutes(begin)
    grid = begin.replace(minute=begin.minute - begin.minute % 15, second=0, microsecond=0)
    point = grid + _OFFSET_STEP
    while point < end:
        offset = _offset_minutes(point)
        if offset != current:
            yield begin, point, current
            begin, current = point, offset
        point += _OFFSET_STEP
    yield begin, end, current


def _seconds_of_day(value: time) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


# 時と分を (asleep, observed, daytime_asleep) にまとめた、現地の（日, 時）ごとの分数。
HourTotals = dict[tuple[date, int], tuple[int, int, int]]


class SleepStore:
    """分ごとの睡眠の状態と、時ごとの検出の統計を SQLite に保存する。"""

    def __init__(self, database: Database) -> None:
        self.database = database

    def write_minutes(self, records: Sequence[MinuteRecord]) -> None:
        """分の記録を書く。同じ分があれば上書きする。"""
        valid = get_args(SleepState)
        for record in records:
            if record.state not in valid:
                raise ValueError(f"睡眠の状態が不正です: {record.state!r}")
        with self.database.connect() as db:
            db.executemany(
                """INSERT INTO sleep_minutes (minute, state, observed_seconds)
                VALUES (?, ?, ?)
                ON CONFLICT(minute) DO UPDATE SET
                    state=excluded.state, observed_seconds=excluded.observed_seconds""",
                [(_stamp(r.minute), r.state, r.observed_seconds) for r in records],
            )

    def add_detection(
        self, hour: datetime, present_seconds: float, detected_seconds: float
    ) -> None:
        """時の始まりごとに、在室の秒数と犬を検出できた秒数を加算する。"""
        with self.database.connect() as db:
            db.execute(
                """INSERT INTO sleep_detection_hours (hour, present_seconds, detected_seconds)
                VALUES (?, ?, ?)
                ON CONFLICT(hour) DO UPDATE SET
                    present_seconds=present_seconds + excluded.present_seconds,
                    detected_seconds=detected_seconds + excluded.detected_seconds""",
                (_stamp(hour), present_seconds, detected_seconds),
            )

    def minutes(self, start: datetime, end: datetime) -> list[MinuteRecord]:
        """start <= minute < end の記録を時刻順に返す。"""
        with self.database.connect() as db:
            rows = db.execute(
                """SELECT minute, state, observed_seconds FROM sleep_minutes
                WHERE minute >= ? AND minute < ? ORDER BY minute""",
                (_stamp(start), _stamp(end)),
            ).fetchall()
        return [MinuteRecord(datetime.fromisoformat(m), s, float(o)) for m, s, o in rows]

    def local_hours(
        self, start: datetime, end: datetime, daytime: tuple[time, time] | None = None
    ) -> HourTotals:
        """start <= minute < end の記録を、現地の（日, 時）ごとに（眠っていた分, 判定できた分,
        そのうち昼の時間帯 daytime に眠っていた分）にまとめる。unknown は数えない。

        画面は数週間分（数万行）を数えるので、分ごとに読まず SQL でまとめる。現地の時刻は
        Python の astimezone と同じプロセスのタイムゾーンで決め、時差が一定の区間ごとに
        時差を足して求める（夏時間の切り替えをまたいでも、分ごとに数えたときと同じ）。
        """
        # 昼の時間帯を、現地の0時からの秒と長さにする（日をまたがない。config.parse_daytime）。
        day_from = _seconds_of_day(daytime[0]) if daytime else 0
        day_length = _seconds_of_day(daytime[1]) - day_from if daytime else 0
        totals: HourTotals = {}
        with self.database.connect() as db:
            for begin, finish, offset in _offset_segments(start, end):
                # 時刻の解釈は1行1回にする（strftime を何度も呼ぶと数倍遅い）。unixepoch は
                # SQLite 3.38 より前にないので、julianday から1970年からの秒を求める。
                # SQLite はサブクエリを外の集計に展開すると local を使う箇所ごとに解釈し直す
                # ので、LIMIT -1 で展開を止める。
                rows = db.execute(
                    """SELECT local / 3600, SUM(asleep), COUNT(*),
                        SUM(asleep AND (local - :day_from) % 86400 < :day_length)
                    FROM (SELECT CAST(ROUND((julianday(minute) - 2440587.5) * 86400) AS INTEGER)
                                 + :offset AS local,
                                 state = 'asleep' AS asleep
                          FROM sleep_minutes
                          WHERE minute >= :begin AND minute < :finish AND state != 'unknown'
                          LIMIT -1)
                    GROUP BY local / 3600""",
                    {
                        "offset": offset * 60,
                        "day_from": day_from,
                        "day_length": day_length,
                        "begin": _stamp(begin),
                        "finish": _stamp(finish),
                    },
                ).fetchall()
                for hour_index, asleep, observed, daytime_asleep in rows:
                    # 時差を足した秒なので、UTC として読むと現地の日と時になる。
                    local = datetime.fromtimestamp(hour_index * 3600, UTC)
                    key = (local.date(), local.hour)
                    # 夏時間が終わる日は同じ現地の時が2つの区間に出るので、足し合わせる。
                    before = totals.get(key, (0, 0, 0))
                    totals[key] = (
                        before[0] + asleep,
                        before[1] + observed,
                        before[2] + (daytime_asleep if daytime else 0),
                    )
        return totals

    def states(self, start: datetime, end: datetime) -> list[tuple[int, SleepState]]:
        """start <= minute < end の unknown 以外の記録を、時刻順に（1970年からの分, 状態）で返す。

        夜の一覧と比較は何夜分も数えるので、時刻を Python で1件ずつ解釈せず SQL で整数にする。
        """
        with self.database.connect() as db:
            rows = db.execute(
                """SELECT CAST(ROUND((julianday(minute) - 2440587.5) * 1440) AS INTEGER), state
                FROM sleep_minutes
                WHERE minute >= ? AND minute < ? AND state != 'unknown' ORDER BY minute""",
                (_stamp(start), _stamp(end)),
            ).fetchall()
        return [(int(m), s) for m, s in rows]

    def detection_hours(
        self, start: datetime, end: datetime
    ) -> dict[datetime, tuple[float, float]]:
        """start <= hour < end の、時ごとの（在室秒, 検出秒）。"""
        with self.database.connect() as db:
            rows = db.execute(
                """SELECT hour, present_seconds, detected_seconds FROM sleep_detection_hours
                WHERE hour >= ? AND hour < ?""",
                (_stamp(start), _stamp(end)),
            ).fetchall()
        return {datetime.fromisoformat(h): (float(p), float(d)) for h, p, d in rows}
