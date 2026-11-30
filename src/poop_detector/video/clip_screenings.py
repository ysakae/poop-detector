"""判定の前のふるい分けの指標を記録する clip_screenings テーブル。"""

import json
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, cast

from ..records.database import Database
from ..timezones import to_local

if TYPE_CHECKING:
    from ..experimental.screening import Screening, ScreeningCost
    from .clips import ClipRow

# 指標の列。experimental.screening.Screening の項目と同じ順に並べる。
COLUMNS = (
    "sampled",
    "tray_frames",
    "weak_tray_frames",
    "tray_seconds",
    "weak_tray_seconds",
    "unaligned",
    "located",
    "net_turning",
    "path_length",
    "stop_seconds",
)
# 指標を求めた所要時間（秒）と犬検出の推論の回数（版47）。それより前の記録は空。
COST_COLUMNS = ("elapsed_seconds", "predictions")

# 短い出入りとして判定を後回しにする条件（#152）。c は clips、s は clip_screenings の別名。
# 後回し（clip_reviews.AssessmentStore.pending）と集計（ScreeningStore.daily）で共有する。
# s.version は SCREENING_VERSION と比べること。
SHORT_VISIT_CLIP = "c.source IN ('dog_enter','dog_exit','dog_visit') AND c.interrupted=0"
SHORT_VISIT_SCREENING = """s.version=?
    AND s.weak_tray_seconds>0 AND s.weak_tray_seconds<5-0.000001
    AND s.weak_tray_frames<=3 AND s.sampled>s.unaligned
    AND 10*s.unaligned<=s.sampled"""


@dataclass(frozen=True)
class ScreeningDay:
    """ふるい分けの1日分の集計。平均と割合は、所要時間を記録した行だけで求める（なければ None）。"""

    day: date  # ローカル時刻の日付
    clips: int  # ふるい分けた動画の本数
    measured: int  # そのうち所要時間と推論の回数を記録した本数
    seconds: float | None  # 1本あたりの平均の所要時間
    predictions: float | None  # 1本あたりの平均の推論の回数
    ratio: float | None  # 推論の回数の合計を、調べたコマ（sampled）の合計で割った値
    short_visits: int  # 短い出入りとして後回しにする条件に当てはまった本数


class ScreeningStore:
    """clip_screenings テーブル。動画1本につき、最後に求めた指標を1行持つ。"""

    def __init__(self, database: Database) -> None:
        self.connect = database.connect

    def save(
        self,
        clip_id: str,
        screening: "Screening",
        version: int | None = None,
        *,
        cost: "ScreeningCost | None" = None,
    ) -> bool:
        """指標を保存する。変換済みの動画がなければ保存せず False を返す。

        cost（所要時間と推論の回数）を渡さなければ、その列は空にする。
        """
        from ..experimental.screening import SCREENING_VERSION

        values = asdict(screening)
        columns = (*COLUMNS, *COST_COLUMNS)
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{column}=excluded.{column}" for column in columns)
        with self.connect() as db:
            # 列名は上の固定の COLUMNS・COST_COLUMNS だけで、値はプレースホルダーで渡す。
            cursor = db.execute(
                f"""INSERT INTO clip_screenings (clip_id, version, screened_at, {", ".join(columns)})
                SELECT id, ?, ?, {placeholders} FROM clips WHERE id=? AND status='ready'
                ON CONFLICT(clip_id) DO UPDATE SET version=excluded.version,
                screened_at=excluded.screened_at, {updates}""",  # noqa: S608
                (
                    SCREENING_VERSION if version is None else version,
                    datetime.now(UTC).isoformat(),
                    *(values[column] for column in COLUMNS),
                    None if cost is None else cost.seconds,
                    None if cost is None else cost.predictions,
                    clip_id,
                ),
            )
            return cursor.rowcount == 1

    def daily(self, since: datetime) -> list[ScreeningDay]:
        """since より後に求めた指標を、ローカル時刻の日ごとに集計する（古い日から）。

        短い出入りの本数は、後回しと同じ条件に当てはまった本数（実際に後回しにしたかは残らない）。
        """
        from ..experimental.screening import SCREENING_VERSION

        with self.connect() as db:
            # 条件はこのモジュールの固定の文字列だけで組み立て、値はプレースホルダーで渡す。
            rows = db.execute(
                f"""SELECT s.screened_at, s.sampled, s.elapsed_seconds, s.predictions,
                    ({SHORT_VISIT_CLIP} AND {SHORT_VISIT_SCREENING}) AS short
                FROM clip_screenings s JOIN clips c ON c.id=s.clip_id
                WHERE s.screened_at>? ORDER BY s.screened_at""",  # noqa: S608
                (SCREENING_VERSION, since.astimezone(UTC).isoformat()),
            ).fetchall()
        groups: dict[date, list[Any]] = {}
        for row in rows:
            groups.setdefault(to_local(row["screened_at"]).date(), []).append(row)
        days = []
        for day, group in groups.items():
            measured = [row for row in group if row["elapsed_seconds"] is not None]
            count = len(measured)
            sampled = sum(row["sampled"] for row in measured)
            predicted = sum(row["predictions"] for row in measured)
            days.append(
                ScreeningDay(
                    day=day,
                    clips=len(group),
                    measured=count,
                    seconds=sum(row["elapsed_seconds"] for row in measured) / count
                    if count
                    else None,
                    predictions=predicted / count if count else None,
                    ratio=predicted / sampled if sampled else None,
                    short_visits=sum(bool(row["short"]) for row in group),
                )
            )
        return days

    def get(self, clip_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM clip_screenings WHERE clip_id=?", (clip_id,)).fetchone()
        return dict(row) if row else None

    def targets(
        self, signatures: Collection[str], limit: int, clip_id: str | None = None
    ) -> list["ClipRow"]:
        """指標を求める、signatures のどれかの画角で録った変換済みの動画（新しい順）。

        clip_id を指定すると、記録済みでも返す（求め直す）。
        """
        query = """SELECT c.* FROM clips c LEFT JOIN clip_screenings s ON s.clip_id=c.id
            WHERE c.status='ready' AND c.interrupted=0
            AND c.scene_signature IN (SELECT value FROM json_each(?))"""
        params: list[object] = [json.dumps(sorted(signatures))]
        if clip_id is None:
            query += " AND s.clip_id IS NULL"
        else:
            query += " AND c.id=?"
            params.append(clip_id)
        with self.connect() as db:
            rows = db.execute(query + " ORDER BY c.requested_at DESC LIMIT ?", (*params, limit))
            return [cast("ClipRow", dict(row)) for row in rows]
