"""家族が犬と一緒に家を空けている区間（一緒にお出かけ）を保存する。

お出かけの間は犬が家にいないので、監視は録画・判定・記録・通知を止め、ライブ映像だけを続ける
（commands/run.py の _Outing、commands/context.py の見張り）。
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import uuid4

from .away_periods import set_away
from .database import Database
from .events import utcnow

# 帰宅予定日を過ぎてもお出かけのままなら、翌日のこの時刻（ローカル）から一度だけ知らせる。
# 夜中に届かないよう、朝にしている。
REMIND_HOUR = 9


class OutingActiveError(ValueError):
    """一緒にお出かけの間に、お留守番を始めようとした。"""


@dataclass(frozen=True)
class Outing:
    """お出かけの1区間。ended_at が None ならお出かけ中。"""

    id: str
    started_at: datetime
    ended_at: datetime | None
    planned_return: date | None
    reminded: bool = False

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """[start, end) と重なるか。続いている区間は今まで続いているとみなす。"""
        return self.started_at < end and (self.ended_at is None or self.ended_at > start)


def _outing(row: sqlite3.Row) -> Outing:
    ended, planned = row["ended_at"], row["planned_return"]
    return Outing(
        row["id"],
        datetime.fromisoformat(row["started_at"]),
        datetime.fromisoformat(ended) if ended else None,
        date.fromisoformat(planned) if planned else None,
        row["reminded_at"] is not None,
    )


def open_outing(db: sqlite3.Connection) -> Outing | None:
    row = db.execute("SELECT * FROM outings WHERE ended_at IS NULL LIMIT 1").fetchone()
    return _outing(row) if row else None


class Outings:
    """outings テーブル。"""

    def __init__(self, database: Database) -> None:
        self.database = database

    def current(self) -> Outing | None:
        with self.database.connect() as db:
            return open_outing(db)

    def start(self, user: str, planned_return: date | None) -> None:
        """お出かけを始める。お留守番中なら同じトランザクションで在宅に戻す（犬も出かけるため）。

        すでにお出かけ中なら何もしない（押し直しで始まりの時刻を変えない）。
        """
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if open_outing(db) is not None:
                return
            set_away(db, False, user)
            db.execute(
                "INSERT INTO outings (id, started_at, planned_return, started_by) "
                "VALUES (?, ?, ?, ?)",
                (
                    uuid4().hex,
                    utcnow(),
                    planned_return.isoformat() if planned_return else None,
                    user,
                ),
            )

    def end(self, user: str) -> None:
        with self.database.connect() as db:
            db.execute(
                "UPDATE outings SET ended_at=?, ended_by=? WHERE ended_at IS NULL",
                (utcnow(), user),
            )

    def recent(self, limit: int = 30) -> list[Outing]:
        with self.database.connect() as db:
            rows = db.execute(
                "SELECT * FROM outings ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_outing(row) for row in rows]

    def between(self, start: datetime, end: datetime) -> list[Outing]:
        """[start, end) と重なる区間。区間は少ないので、索引で始まりだけ絞って Python で比べる。"""
        with self.database.connect() as db:
            rows = db.execute(
                "SELECT * FROM outings WHERE started_at < ? ORDER BY started_at",
                (end.isoformat(),),
            ).fetchall()
        return [o for o in map(_outing, rows) if o.overlaps(start, end)]

    def days(self, first: date, last: date) -> set[date]:
        """first から last のローカルの日のうち、一部でもお出かけの区間と重なる日。

        日ごとの集計（features.daily_trends・features.night）が、犬のいなかった日を値なしにする。
        """
        start = datetime.combine(first, time.min).astimezone()
        end = datetime.combine(last + timedelta(days=1), time.min).astimezone()
        found = set()
        for outing in self.between(start, end):
            day = max(first, outing.started_at.astimezone().date())
            while day <= last:
                begin = datetime.combine(day, time.min).astimezone()
                if not outing.overlaps(begin, begin + timedelta(days=1)):
                    break
                found.add(day)
                day += timedelta(days=1)
        return found

    def overdue(self, now: datetime) -> Outing | None:
        """帰宅予定日を過ぎてもお出かけのままで、まだ知らせていない区間。now はタイムゾーン付き。"""
        current = self.current()
        if current is None or current.planned_return is None or current.reminded:
            return None
        local = now.astimezone()
        due = datetime.combine(
            current.planned_return + timedelta(days=1), datetime.min.time()
        ).astimezone() + timedelta(hours=REMIND_HOUR)
        return current if local >= due else None

    def mark_reminded(self, identifier: str) -> None:
        with self.database.connect() as db:
            db.execute("UPDATE outings SET reminded_at=? WHERE id=?", (utcnow(), identifier))
