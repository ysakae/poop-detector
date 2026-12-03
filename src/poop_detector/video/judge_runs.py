"""判定器を呼んだ記録（judge_runs テーブル）と、期間別の回数の集計。

判定の台帳（video_assessments）は動画1本につき1行で、失敗した判定は再試行で上書きされる。
使用量は CLI を呼んだ回数で数えたいので、呼ぶたびに1行を追記する別の表に分けている。
記録するのは判定器・モデル・用途・時刻・成否と失敗の種類（judge_failures）だけで、
CLI の応答や画像は入れない。
"""

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..records.database import Database
from .gemini_api import GeminiApiJudge
from .judge_failures import FailureCause, JudgeCallError, failure_cause
from .token_usage import TokenUsage

if TYPE_CHECKING:
    from .review import VideoJudge

logger = logging.getLogger(__name__)

# 監視と video-review の判定（review）、判定器の比較（benchmark）、
# ごはんの相談（advice）、フードのカロリー探し（food_lookup）、床の候補の判定（floor）、
# 留守中のまとめの要約（digest）。
PURPOSES = ("review", "benchmark", "advice", "food_lookup", "floor", "digest")
# 1時間あたりの上限（review.max_per_hour）の対象にする用途。相談は数えない。
REVIEW_PURPOSES = ("review", "benchmark")
# 時刻（?）の2日前を、UTC の ISO 8601 の文字列で比べられる形にする式。時差が1日より小さい行は、
# 文字列で比べてもこれより前に並ばない。区切りが空白の行も、日付が違うので日付で比べられる。
_FLOOR = "strftime('%Y-%m-%dT%H:%M:%S', julianday(?) - 2)"


@dataclass(frozen=True)
class JudgeRunUsage:
    """判定器・モデル・用途ごとの、期間別の呼び出し回数と直近の呼び出し。"""

    provider: str
    model: str | None
    purpose: str
    today: int
    last_7_days: int
    last_30_days: int
    this_month: int
    total: int
    failures: int
    last_at: str
    last_failed: bool
    # 直近30日のうち、CLI がトークン数を出した呼び出しの回数と、その合計。
    measured: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0


def _boundaries(now: datetime) -> tuple[str, str, str, str]:
    """今日・7日前・30日前・今月の始まり（ローカル時刻で区切り、UTC の ISO 8601 で返す）。"""
    local = now.astimezone()
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    month = today.replace(day=1)

    def utc(moment: datetime) -> str:
        return moment.astimezone(UTC).isoformat()

    return utc(today), utc(local - timedelta(days=7)), utc(local - timedelta(days=30)), utc(month)


class JudgeRunLog:
    """judge_runs テーブル。判定器を呼ぶたびに1行を追記し、期間別に数える。"""

    def __init__(self, database: Database) -> None:
        self.connect = database.connect

    def record(
        self,
        provider: str,
        model: str | None,
        purpose: str,
        *,
        failed: bool,
        at: datetime | None = None,
        usage: TokenUsage | None = None,
        failure: str | None = None,
        failure_detail: str | None = None,
    ) -> None:
        if purpose not in PURPOSES:
            raise ValueError(f"判定器の用途は {'、'.join(PURPOSES)} のいずれかです")
        # 種類と詳細の形を確かめる（決まった種類と、番号などの短い語だけを残す）。
        cause = JudgeCallError("", failure, failure_detail) if failure else None
        stamp = (at or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connect() as db:
            db.execute(
                "INSERT INTO judge_runs (provider, model, purpose, ran_at, failed,"
                " input_tokens, cached_tokens, output_tokens, failure, failure_detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    provider,
                    model,
                    purpose,
                    stamp,
                    int(failed),
                    usage.input_tokens if usage else None,
                    usage.cached_tokens if usage else None,
                    usage.output_tokens if usage else None,
                    cause.kind if cause else None,
                    cause.detail if cause else None,
                ),
            )

    def failure_counts(
        self, since: datetime, purpose: str = "review"
    ) -> list[tuple[str | None, int]]:
        """since 以降に purpose で失敗した呼び出しを、種類ごとに数える（多い順）。

        種類を記録する前の失敗は、種類を None として数える。
        """
        with self.connect() as db:
            rows = db.execute(
                """SELECT failure, COUNT(*) AS n FROM judge_runs
                WHERE failed = 1 AND purpose = ? AND julianday(ran_at) >= julianday(?)
                GROUP BY failure ORDER BY n DESC, failure IS NULL, failure""",
                (purpose, since.astimezone(UTC).isoformat()),
            ).fetchall()
        return [(row["failure"], int(row["n"])) for row in rows]

    def count_since(self, since: datetime, purposes: Sequence[str] = REVIEW_PURPOSES) -> int:
        """since 以降に purposes の用途で判定器を呼んだ回数（成否は問わない）。"""
        marks = ", ".join("?" for _ in purposes)
        with self.connect() as db:
            # 組み立てるのは "?" の並びだけで、用途の値はプレースホルダーで渡すので安全。
            row = db.execute(
                f"SELECT COUNT(*) FROM judge_runs WHERE julianday(ran_at) >= julianday(?)"  # noqa: S608
                f" AND purpose IN ({marks})",
                (since.astimezone(UTC).isoformat(), *purposes),
            ).fetchone()
        return int(row[0])

    def trailing_failures(self, purpose: str = "review") -> int:
        """purpose の呼び出しが、直近で続けて失敗している回数（最後が成功なら 0）。

        最後の成功を1回探し、それより新しい呼び出しを数える。同じ時刻なら、あとに書いた行
        （id が大きい）を新しいとみなす。行の組み合わせを数えると、記録が増えるほど遅くなる。

        時刻の索引（judge_runs_by_time）を新しい側からたどり、文字列で最も新しい成功の
        2日前（_FLOOR）より文字列で後の行だけを、時刻を解釈して正確に比べる。UTC 以外の
        時差で書かれた行（版15の移行で写した古い判定）も、時差は1日より小さいので入る。
        """
        with self.connect() as db:
            recent = db.execute(
                """SELECT ran_at FROM judge_runs INDEXED BY judge_runs_by_time
                WHERE purpose = ? AND failed = 0 AND julianday(ran_at) IS NOT NULL
                ORDER BY ran_at DESC LIMIT 1""",
                (purpose,),
            ).fetchone()
            if recent is not None:
                # 埋め込むのは定数の式 _FLOOR だけで、値はプレースホルダーで渡すので安全。
                last = db.execute(
                    f"""SELECT julianday(ran_at), id, ran_at FROM judge_runs
                    WHERE purpose = ? AND failed = 0 AND ran_at >= {_FLOOR}
                    ORDER BY julianday(ran_at) DESC, id DESC LIMIT 1""",  # noqa: S608
                    (purpose, recent[0]),
                ).fetchone()
                row = db.execute(
                    f"""SELECT COUNT(*) FROM judge_runs WHERE purpose = ? AND ran_at >= {_FLOOR}
                    AND (julianday(ran_at), id) > (?, ?)""",  # noqa: S608
                    (purpose, last[2], last[0], last[1]),
                ).fetchone()
                return int(row[0])
            # 時刻を解釈できる成功がない（成功がまだない）ときは、すべての行を調べる。
            last = db.execute(
                """SELECT julianday(ran_at), id FROM judge_runs WHERE purpose = ? AND failed = 0
                ORDER BY julianday(ran_at) DESC, id DESC LIMIT 1""",
                (purpose,),
            ).fetchone()
            if last is None:
                row = db.execute(
                    "SELECT COUNT(*) FROM judge_runs WHERE purpose = ?", (purpose,)
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT COUNT(*) FROM judge_runs WHERE purpose = ?
                    AND (julianday(ran_at), id) > (?, ?)""",
                    (purpose, last[0], last[1]),
                ).fetchone()
        return int(row[0])

    def usage(self, now: datetime | None = None) -> list[JudgeRunUsage]:
        """判定器・モデル・用途ごとの回数。直近に使ったものから並べる。"""
        today, week, month_window, month = _boundaries(now or datetime.now(UTC))
        with self.connect() as db:
            # 時刻の解釈（julianday）は1行1回にする。SQLite はサブクエリを外の集計に展開すると
            # 使った箇所ごとに解釈し直す（1年分で数十ms）ので、LIMIT -1 で展開を止める。
            # 古い行は UTC 以外の時差で書かれていることがあるので、文字列では比べない。
            # 直近の呼び出しは、時刻の索引を新しい順にたどって探す（索引の後ろには id が並ぶ）。
            # 指定しないと SQLite は組み合わせごとに全行を並べ替える。
            rows = db.execute(
                """SELECT provider, model, purpose,
                SUM(t >= julianday(:today)) AS today,
                SUM(t >= julianday(:week)) AS last_7_days,
                SUM(t >= julianday(:month_window)) AS last_30_days,
                SUM(t >= julianday(:month)) AS this_month,
                COUNT(*) AS total, SUM(failed) AS failures, MAX(ran_at) AS last_at,
                SUM(input_tokens IS NOT NULL AND t >= julianday(:month_window)) AS measured,
                TOTAL(CASE WHEN t >= julianday(:month_window) THEN input_tokens END) AS input,
                TOTAL(CASE WHEN t >= julianday(:month_window) THEN cached_tokens END) AS cached,
                TOTAL(CASE WHEN t >= julianday(:month_window) THEN output_tokens END) AS output,
                (SELECT b.failed FROM judge_runs b INDEXED BY judge_runs_by_time
                 WHERE b.provider IS a.provider AND b.model IS a.model AND b.purpose=a.purpose
                 ORDER BY b.ran_at DESC, b.id DESC LIMIT 1) AS last_failed
                FROM (SELECT provider, model, purpose, ran_at, failed, input_tokens,
                             cached_tokens, output_tokens, julianday(ran_at) AS t
                      FROM judge_runs LIMIT -1) a
                GROUP BY provider, model, purpose ORDER BY last_at DESC""",
                {"today": today, "week": week, "month_window": month_window, "month": month},
            ).fetchall()
        return [
            JudgeRunUsage(
                row["provider"],
                row["model"],
                row["purpose"],
                row["today"],
                row["last_7_days"],
                row["last_30_days"],
                row["this_month"],
                row["total"],
                row["failures"],
                row["last_at"],
                bool(row["last_failed"]),
                row["measured"],
                int(row["input"]),
                int(row["cached"]),
                int(row["output"]),
            )
            for row in rows
        ]


class RecordingJudge:
    """判定器を包み、judge を呼ぶたびに成否を記録する（判定の結果と例外はそのまま返す）。"""

    def __init__(
        self,
        judge: "VideoJudge",
        log: JudgeRunLog,
        provider: str,
        model: str | None,
        purpose: str,
    ) -> None:
        self.inner = judge
        self.log = log
        self.provider = provider
        self.model = judge.model if isinstance(judge, GeminiApiJudge) else model
        self.purpose = purpose
        self.name = judge.name
        # 直近の呼び出しが失敗したか。まだ呼んでいなければ None。
        self.failed: bool | None = None

    @property
    def last_usage(self) -> TokenUsage | None:
        """包んだ判定器が直近の呼び出しで使ったトークン数（出さない判定器は None）。"""
        usage = getattr(self.inner, "last_usage", None)
        return usage if isinstance(usage, TokenUsage) else None

    def check(self) -> None:
        self.inner.check()

    def judge(
        self, folder: Path, prompt: str, images: Sequence[str], schema: dict[str, Any]
    ) -> object:
        try:
            output = self.inner.judge(folder, prompt, images, schema)
        except BaseException as error:
            self.failed = True
            cause = failure_cause(error)
            # 種類と詳細だけを出す。例外の文言には CLI の出力が入りうる。
            logger.warning(
                "判定器の呼び出しに失敗しました（%s: %s%s）",
                self.provider,
                cause.kind,
                f" {cause.detail}" if cause.detail else "",
            )
            self._record(cause)
            raise
        self.failed = False
        self._record(None)
        return output

    def _record(self, failure: FailureCause | None) -> None:
        # トークン数は、出せる判定器だけが last_usage に置く。
        usage = self.last_usage
        try:
            self.log.record(
                self.provider,
                self.model,
                self.purpose,
                failed=failure is not None,
                usage=usage,
                failure=failure.kind if failure else None,
                failure_detail=failure.detail if failure else None,
            )
        except sqlite3.Error:
            # 使用量の記録が書けなくても、判定そのものは続ける。
            logger.warning("判定器の呼び出しを記録できませんでした（%s）", self.provider)
