"""判定器が使えないことを、すべての画面の上の帯で知らせる。

判定器の確認は CLI を起動して数秒かかるので、画面を描くたびには確かめない。GUI のサーバーの
見張りのスレッド（judge_status_watch）が CHECK_SECONDS ごとに確かめ、結果を JudgeStatusBoard に
置く。共通の枠はそれを読むだけにする。
"""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from ..config import Config
from ..features.outages import Outage
from ..timezones import to_local
from ..video.judge_runs import PURPOSES
from ..video.providers import PROVIDER_NAMES

if TYPE_CHECKING:
    from .server import GuiApp

logger = logging.getLogger(__name__)

# 確かめ直す間隔。CLI にログインし直してから帯が消えるまで、最長でこの秒数（と確認の使い回しの
# JudgeReadiness.REUSE_SECONDS）かかる。
CHECK_SECONDS = 120.0
# この日数のうちに判定器を呼んでいれば、動画の自動判定を使っていなくても判定器を使う人とみなす。
IN_USE_DAYS = 30
# 管理者が判定器を直す画面。
MODELS_PAGE = "/manage/models"

Level = Literal["fallback", "down", "failing"]


@dataclass(frozen=True)
class JudgeStatus:
    """判定器の不調。fallback は主が使えず予備で動いている、down はどれも使えない、
    failing は確認は通るが呼び出しが続けて失敗している（判定器の停止の記録が続いている）。

    reason は主の判定器が使えない理由（このパッケージの案内の文言）、fallback は使える予備の名前、
    since は呼び出しの失敗が始まった時刻（UTC の ISO 8601）。
    """

    level: Level
    primary: str
    reason: str | None
    fallback: str | None
    since: str | None


@dataclass(frozen=True)
class JudgeNotice:
    """共通の枠に出す帯。state は見た目の区分（warn・error）、link は直す画面（管理者だけ）。"""

    text: str
    state: str
    link: str | None


def _name(provider: str) -> str:
    return PROVIDER_NAMES.get(provider, provider)


def assess(
    config: Config,
    problem: Callable[[str, str], str | None],
    outage: Outage | None,
    *,
    in_use: bool,
) -> JudgeStatus | None:
    """判定器の不調。問題がなければ None。

    予備の判定器は、主の判定器が使えないときだけ確かめる（確認は CLI を起動するため）。
    """
    if not in_use and outage is None:
        return None
    primary = _name(config.review_provider)
    reason = problem(config.review_provider, config.review_model)
    if reason is None:
        if outage is None:
            return None
        return JudgeStatus("failing", primary, None, None, outage.started_at)
    for provider, model in config.fallback_judges:
        if problem(provider, model) is None:
            return JudgeStatus("fallback", primary, reason, _name(provider), None)
    return JudgeStatus("down", primary, reason, None, None)


def _since_label(since: str) -> str:
    local = to_local(since)
    return f"{local.month}月{local.day}日 {local:%H:%M}"


def notice_for(status: JudgeStatus | None, *, admin: bool) -> JudgeNotice | None:
    """見ている人に出す帯。直せない家族には、予備で動いている間は出さず、止まったことだけを伝える。"""
    if status is None:
        return None
    if not admin:
        if status.level == "fallback":
            return None
        return JudgeNotice(
            "AI の機能（動画の自動判定・ごはんの相談・カロリー探し）がいま使えません。"
            "管理者に伝えてください。",
            "error",
            None,
        )
    if status.level == "fallback":
        text = (
            f"主の判定器（{status.primary}）が使えないため、予備の {status.fallback} で動いています。"
            f"理由：{status.reason}"
        )
        return JudgeNotice(text, "warn", MODELS_PAGE)
    if status.level == "down":
        text = (
            f"判定器が使えません（{status.primary}：{status.reason}）。"
            "動画の自動判定・ごはんの相談・カロリー探しが止まっています。"
        )
        return JudgeNotice(text, "error", MODELS_PAGE)
    since = _since_label(status.since) if status.since else "しばらく前"
    text = (
        f"判定器（{status.primary}）の呼び出しが {since} から続けて失敗しています。"
        "動画の自動判定の結果が届きません。"
    )
    return JudgeNotice(text, "error", MODELS_PAGE)


class JudgeStatusBoard:
    """直近に確かめた判定器の不調。見張りのスレッドが書き、画面を描くスレッドが読む。"""

    def __init__(self) -> None:
        self.status: JudgeStatus | None = None


def refresh_app(app: "GuiApp", problem: Callable[[str, str], str | None] | None = None) -> None:
    """いまの設定・判定器を呼んだ記録・判定器の停止の記録から、帯の状態を求め直す。"""
    config = Config.load(app.config_path) if app.config_path is not None else Config()
    since = datetime.now(UTC) - timedelta(days=IN_USE_DAYS)
    in_use = (
        config.video_review_enabled
        or app.review_enabled
        or app.clips.judge_runs.count_since(since, PURPOSES) > 0
    )
    app.judge_status.status = assess(
        config,
        problem or app.judge_readiness.problem,
        app.outages.current("judge"),
        in_use=in_use,
    )


@contextmanager
def judge_status_watch(app: "GuiApp", seconds: float = CHECK_SECONDS) -> Iterator[None]:
    """GUI の稼働中、判定器の不調を seconds ごとに確かめ直すスレッドを動かす。"""
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            try:
                refresh_app(app)
            except Exception as error:  # スレッドを止めないため、型名だけ記録して続ける
                logger.warning("判定器の状態を確かめられませんでした（%s）", type(error).__name__)
            stop.wait(seconds)

    thread = threading.Thread(target=run, daemon=True, name="judge-status")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)
