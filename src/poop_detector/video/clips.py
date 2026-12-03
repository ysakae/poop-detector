"""動画の保存要求と状態の台帳（監視と GUI の両方から使う）。"""

import builtins
import logging
import os
import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypedDict, cast, get_args
from uuid import uuid4

from ..atomic_file import write_bytes
from ..records.events import (
    Store,
    utcnow,
)

if TYPE_CHECKING:
    from .benchmark_candidates import BenchmarkCandidates
    from .clip_labels import ClipLabels
    from .clip_reviews import AssessmentStore, CirclingReviews
    from .clip_screenings import ScreeningStore
    from .judge_runs import JudgeRunLog
    from .review_dismissals import ReviewDismissals

CLIP_LABELS = {
    "feces": "うんち",
    "urine": "おしっこ",
    "both": "両方",
    "none": "うんち・おしっこなし",
    "uncertain": "判断できない",
}
# 新たに出た便の状態（#294）。normal: 形がある、soft: やわらかい、diarrhea: 形のない下痢、
# unknown: 見分けられない。自動判定（review）と人のラベル（clip_labels）で使う。
STOOL_CONDITIONS = ("normal", "soft", "diarrhea", "unknown")
ACTIVITIES = {
    "other": "その他・未分類",
    "feeding": "食事",
    "sitting": "座る",
    "lying": "伏せる・寝る",
    "sniffing": "匂いを嗅ぐ",
    "scratching": "体を掻く",
    "walking": "歩く・通過する",
    "excreting": "うんち・おしっこをする動作",
}
logger = logging.getLogger(__name__)
CAPTURE_STATUS_MAX_AGE = 10

# 動画の保存要求のきっかけ。dog_visit は短い入退場をまとめた録画で、要求としては受け付けない。
RequestSource: TypeAlias = Literal[
    "manual", "detected", "dog_enter", "dog_exit", "early_alert", "outside_stay", "toilet_reentry"
]
ClipSource: TypeAlias = RequestSource | Literal["dog_visit"]
DOG_VISIT_SOURCES = frozenset({"dog_enter", "dog_exit", "dog_visit"})
ClipStatus: TypeAlias = Literal[
    "queued", "recording", "encoding", "ready", "failed", "removing", "removed"
]
# 録画と変換が終わるのを待っている状態。終われば ready か failed に移る。
PENDING_STATUSES: frozenset[str] = frozenset({"queued", "recording", "encoding"})


class ClipRow(TypedDict):
    """clips テーブルの1行。"""

    id: str
    event_id: str | None
    source: ClipSource
    requested_at: str
    status: ClipStatus
    path: str | None
    start_at: str | None
    end_at: str | None
    duration: float | None
    fps: float | None
    trigger_offset: float | None
    pre_available: float | None
    post_available: float | None
    interrupted: int
    error: str | None
    label: str | None
    actual_start_offset: float | None
    actual_end_offset: float | None
    activity: str
    note: str
    scene_signature: str | None
    location: str | None
    tray_stay_seconds: float | None


class AssessmentRow(TypedDict):
    """video_assessments テーブルの1行。"""

    clip_id: str
    label: str | None
    activity: str | None
    start_seconds: float | None
    end_seconds: float | None
    reason: str | None
    observed_at: str | None
    error: str | None
    assessed_at: str
    notice_claimed: int
    notified_at: str | None
    location: str | None
    provider: str
    model: str | None
    endpoint_change: float | None
    stool_seen_at: str | None
    stool_clear_at: str | None
    stool_notified_at: str | None
    notice_label: str | None
    stool_notice_claimed: int


class ClipStore:
    """動画の保存要求・状態・ラベルを events.sqlite3 の clips テーブルで管理する。"""

    def __init__(self, root: str | Path) -> None:
        self.store = Store(root)
        self.root = Path(root)
        (self.root / "clips").mkdir(parents=True, exist_ok=True)

    def connect(self) -> AbstractContextManager[sqlite3.Connection]:
        """events.sqlite3 への接続（スキーマは Store を作ったときに最新になっている）。"""
        return self.store.connect()

    # 動画にひも付く台帳。それぞれ1つのテーブル（とその列）だけを扱う。
    @property
    def assessments(self) -> "AssessmentStore":
        """動画の自動判定（video_assessments）。"""
        from .clip_reviews import AssessmentStore

        return AssessmentStore(self.store.database)

    @property
    def judge_runs(self) -> "JudgeRunLog":
        """判定器を呼んだ記録（judge_runs）。動画には結び付けず、使用量の集計だけに使う。"""
        from .judge_runs import JudgeRunLog

        return JudgeRunLog(self.store.database)

    @property
    def circling(self) -> "CirclingReviews":
        """旋回候補の分析結果（circling_reviews）。"""
        from .clip_reviews import CirclingReviews

        return CirclingReviews(self.store.database)

    @property
    def screenings(self) -> "ScreeningStore":
        """判定の前のふるい分けの指標（clip_screenings）。"""
        from .clip_screenings import ScreeningStore

        return ScreeningStore(self.store.database)

    @property
    def labels(self) -> "ClipLabels":
        """人のラベルと、動画からの記録の確定（clip_confirmations）。"""
        from .clip_labels import ClipLabels

        return ClipLabels(self)

    @property
    def dismissals(self) -> "ReviewDismissals":
        """確認待ちから外した動画（review_dismissals）。"""
        from .review_dismissals import ReviewDismissals

        return ReviewDismissals(self)

    @property
    def benchmark(self) -> "BenchmarkCandidates":
        """判定器の比較に使う評価の候補と条件のタグ（benchmark_candidates）。"""
        from .benchmark_candidates import BenchmarkCandidates

        return BenchmarkCandidates(self)

    def queued(self) -> list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute(
                "SELECT id,source FROM clips WHERE status='queued' ORDER BY requested_at DESC"
            ).fetchall()

    def video_path(self, row: ClipRow | sqlite3.Row | None) -> Path | None:
        """変換済みの動画のパス。clips/ の外を指す行や、ファイルがない行は None。"""
        if not row or row["status"] != "ready" or not row["path"]:
            return None
        path = (self.root / row["path"]).resolve()
        if path.is_relative_to((self.root / "clips").resolve()) and path.is_file():
            return path
        return None

    def live(self) -> bool:
        """直近の録画ハートビートを確認する。旧版の監視は DB の状態を使う。"""
        now = time.time()
        try:
            with (self.root / ".capture-status").open("rb") as status:
                if now - os.fstat(status.fileno()).st_mtime < CAPTURE_STATUS_MAX_AGE:
                    return status.read(1) == b"1"
        except OSError:
            pass
        with self.connect() as db:
            row = db.execute("SELECT * FROM capture_status WHERE id=1").fetchone()
        return bool(row and row["healthy"] and now - row["heartbeat"] < CAPTURE_STATUS_MAX_AGE)

    def heartbeat(self, healthy: bool) -> None:
        try:
            write_bytes(self.root / ".capture-status", b"1" if healthy else b"0")
        except OSError:
            logger.warning("録画の稼働状態を保存できません")

    def request(
        self,
        source: RequestSource = "manual",
        event_id: str | None = None,
        require_live: bool = False,
    ) -> str:
        """動画の保存要求を queued で登録し、ID を返す。監視側の ClipCollector.poll が拾う。"""
        if source not in get_args(RequestSource):
            raise ValueError("保存要求の種類が不正です")
        if require_live and not self.live():
            raise ValueError("監視を動画保存有効で起動し、カメラ接続を確認してください")
        clip_id = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT count(*) FROM clips WHERE status IN ('queued','recording','encoding')"
            ).fetchone()[0]
            if pending >= 4:
                raise ValueError("保存処理中です。完了を待ってください")
            db.execute(
                """INSERT INTO clips(id,event_id,source,requested_at,status)
                VALUES (?,?,?,?,'queued')""",
                (clip_id, event_id, source, utcnow()),
            )
        return clip_id

    # 動画の行に、自動判定と確認待ちから外したかを添える。list と画面の一覧で共通。
    _WITH_ASSESSMENTS = """SELECT c.*, a.label AS review_label, a.error AS review_error,
        a.location AS review_location, a.stool_condition AS review_stool_condition,
        a.assessed_at AS review_assessed_at,
        d.clip_id IS NOT NULL AS review_dismissed
        FROM clips c LEFT JOIN video_assessments a ON a.clip_id=c.id
        LEFT JOIN review_dismissals d ON d.clip_id=c.id"""
    # 画面の一覧の並び。同じ時刻の動画は ID で並べ、ページに分けても欠けも重なりもない。
    _LISTING_ORDER = "c.requested_at DESC, c.id"

    def list(self, include_assessments: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM clips ORDER BY requested_at DESC"
        if include_assessments:
            query = f"{self._WITH_ASSESSMENTS} ORDER BY c.requested_at DESC"
        with self.connect() as db:
            return [dict(row) for row in db.execute(query)]

    def ready_between(self, start: datetime, end: datetime) -> "builtins.list[dict[str, Any]]":
        """start <= 要求の時刻 < end の変換済みの動画を、新しい順に返す。

        要求の時刻は UTC の ISO 8601 で書くので、索引（clips_by_status_time）の文字列の範囲で
        絞る。ほかの時差で書かれた行も漏らさないよう前後に1日広げ、Python の時刻で比べ直す。
        """
        margin = timedelta(days=1)
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM clips WHERE status='ready'
                AND requested_at >= ? AND requested_at < ? ORDER BY requested_at DESC""",
                (
                    (start - margin).astimezone(UTC).isoformat(),
                    (end + margin).astimezone(UTC).isoformat(),
                ),
            ).fetchall()
        return [
            dict(row) for row in rows if start <= datetime.fromisoformat(row["requested_at"]) < end
        ]

    # 以下の listing_* の where は、呼び出し側の固定の条件式（gui.clip_pages.CLIP_FILTERS）だけを
    # 受け取る。clips の別名は c。値はプレースホルダーで渡す。数千本でも、要る行だけを読む。

    def listing(self, where: str, limit: int, offset: int) -> "builtins.list[dict[str, Any]]":
        """where に当てはまる動画を画面の一覧の並びで offset 本目から limit 本（自動判定つき）。"""
        query = (
            f"{self._WITH_ASSESSMENTS} WHERE {where}"
            f" ORDER BY {self._LISTING_ORDER} LIMIT ? OFFSET ?"
        )
        with self.connect() as db:
            return [dict(row) for row in db.execute(query, (limit, offset))]

    def listing_row(self, clip_id: str) -> dict[str, Any] | None:
        """listing と同じ列の1本。なければ None。"""
        with self.connect() as db:
            row = db.execute(f"{self._WITH_ASSESSMENTS} WHERE c.id=?", (clip_id,)).fetchone()
        return dict(row) if row else None

    def listing_position(self, where: str, clip_id: str) -> int | None:
        """where に当てはまる動画の一覧で、clip_id が何本目（0 から）か。当てはまらなければ None。"""
        # where は固定の条件式だけ（上の説明）。ID はプレースホルダーで渡す。
        query = f"""SELECT position FROM (
                SELECT c.id, ROW_NUMBER() OVER (ORDER BY {self._LISTING_ORDER}) - 1 AS position
                FROM clips c WHERE {where}
            ) WHERE id=?"""  # noqa: S608
        with self.connect() as db:
            row = db.execute(query, (clip_id,)).fetchone()
        return int(row[0]) if row else None

    def listing_counts(self, wheres: Mapping[str, str]) -> dict[str, int]:
        """条件の名前ごとに、当てはまる動画の本数。"""
        names = builtins.list(wheres)
        # 条件式は固定の文字列だけ（上の説明）で、利用者の入力は入らない。
        columns = ", ".join(
            f"COALESCE(SUM(CASE WHEN {wheres[name]} THEN 1 ELSE 0 END), 0)" for name in names
        )
        with self.connect() as db:
            row = db.execute(f"SELECT {columns} FROM clips c").fetchone()  # noqa: S608
        return {name: int(value) for name, value in zip(names, row, strict=True)}

    def scene_candidates(self) -> "builtins.list[dict[str, Any]]":
        """画角ごとの確認待ちのまとめ（gui.review_queue.scene_groups）に要る行と列だけを返す。

        確認待ちから外したラベルのない変換済みの動画と、いちばん新しい変換済みの動画
        （いまの画角を決める）。同じ時刻のものはすべて返す。
        """
        query = """SELECT c.id, c.status, c.label, c.requested_at, c.scene_signature,
                d.clip_id IS NOT NULL AS review_dismissed
            FROM clips c LEFT JOIN review_dismissals d ON d.clip_id=c.id
            WHERE c.status='ready' AND (
                (c.label IS NULL AND d.clip_id IS NOT NULL)
                OR c.requested_at=(SELECT max(requested_at) FROM clips WHERE status='ready'))
            ORDER BY c.requested_at DESC"""
        with self.connect() as db:
            return [dict(row) for row in db.execute(query)]

    def dismissed_clips(self) -> "builtins.list[dict[str, Any]]":
        """確認待ちから外した動画の ID と撮影時の画角の署名。"""
        query = """SELECT c.id, c.scene_signature FROM clips c
            JOIN review_dismissals d ON d.clip_id=c.id"""
        with self.connect() as db:
            return [dict(row) for row in db.execute(query)]

    def review_candidates(
        self, sources: Collection[str], labels: Collection[str]
    ) -> "builtins.list[dict[str, Any]]":
        """確認待ちを決めるのに要る行と列だけを返す（gui.review_queue.pending_items 用）。

        list(include_assessments=True) から、確認待ちに入りうる動画（変換済みでラベルがなく、
        外しておらず、検知にひも付くか、発生元が sources か、自動判定が labels）と、
        ひも付く検知を終わらせる動画（ラベルを付けたか外した）だけを選ぶ。
        全画面の確認待ちの件数と更新確認で使うので、動画が数千本あっても軽く保つ。

        検知とは events を結んで絞る。ひも付く検知がラベル済みか手入力の動画は確認待ちに
        入らないので返さず、検知を終わらせる動画は、ひも付く検知がラベルのない差分検知の
        ものだけを返す。組み合わせる検知は Store.unlabeled_detections だけでよい。
        """
        source_marks = ",".join("?" * len(sources))
        label_marks = ",".join("?" * len(labels))
        # 文字列に足すのはプレースホルダーの「?」だけで、値はプレースホルダーで渡す。
        columns = """SELECT c.id, c.event_id, c.source, c.requested_at, c.status, c.label,
                c.scene_signature, a.label AS review_label, a.error AS review_error,
                a.location AS review_location, a.stool_condition AS review_stool_condition,
                d.clip_id IS NOT NULL AS review_dismissed
            FROM clips c LEFT JOIN video_assessments a ON a.clip_id=c.id
            LEFT JOIN review_dismissals d ON d.clip_id=c.id"""
        # 2つの条件は重ならない（ラベルがなく外していない動画と、ラベルを付けたか外した動画）。
        # OR でつなぐと台帳全体を走査するので、UNION ALL に分けてそれぞれの索引を使う
        # （後半は版49の clips_by_event）。
        query = f"""{columns}
            WHERE c.status='ready' AND c.label IS NULL AND d.clip_id IS NULL
              AND (c.event_id IS NOT NULL OR c.source IN ({source_marks})
                   OR a.label IN ({label_marks}))
              AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=c.event_id
                              AND NOT (e.kind='SUSPECTED' AND e.feedback IS NULL))
            UNION ALL {columns}
            WHERE (c.label IS NOT NULL OR d.clip_id IS NOT NULL)
              AND c.event_id IN (SELECT id FROM events WHERE kind='SUSPECTED' AND feedback IS NULL)
            ORDER BY requested_at DESC"""  # noqa: S608
        with self.connect() as db:
            return [dict(row) for row in db.execute(query, [*sources, *labels])]

    def statuses(self, clip_ids: Sequence[str]) -> dict[str, str]:
        """指定した動画の ID と状態だけを返す。台帳にない ID は含めない。"""
        unique = list(dict.fromkeys(clip_ids))
        if not unique:
            return {}
        marks = ",".join("?" * len(unique))
        with self.connect() as db:
            # 文字列に足すのはプレースホルダーの「?」だけで、ID の値はプレースホルダーで渡す。
            query = f"SELECT id,status FROM clips WHERE id IN ({marks})"  # noqa: S608
            rows = db.execute(query, unique)
            return {row["id"]: row["status"] for row in rows}

    def get(self, clip_id: str) -> ClipRow | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        return cast(ClipRow, dict(row)) if row else None

    def for_event(self, event_id: str) -> str | None:
        """検知から作った動画の ID。いくつかあれば最新のもの。"""
        with self.connect() as db:
            row = db.execute(
                "SELECT id FROM clips WHERE event_id=? ORDER BY requested_at DESC LIMIT 1",
                (event_id,),
            ).fetchone()
        return row["id"] if row else None

    def update(self, clip_id: str, **values: object) -> None:
        allowed = {
            "status",
            "source",
            "path",
            "start_at",
            "end_at",
            "duration",
            "fps",
            "trigger_offset",
            "pre_available",
            "post_available",
            "interrupted",
            "error",
            "scene_signature",
            "tray_stay_seconds",
        }
        if not values or not values.keys() <= allowed:
            raise ValueError("更新項目が不正です")
        with self.connect() as db:
            # 列名は上の allowed で許可したものだけ。値はプレースホルダーで渡す。
            db.execute(
                "UPDATE clips SET " + ",".join(f"{k}=?" for k in values) + " WHERE id=?",  # noqa: S608
                (*values.values(), clip_id),
            )
