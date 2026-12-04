"""動画の自動判定に使う判定器の出どころ。設定ファイルの選び直しを、監視を止めずに反映する。

`ReloadingJudge` は設定ファイルの更新時刻を見て、`review.provider` と `review.model` が
変わっていれば新しい判定器を作る。作れないとき（未ログインなど）は前の判定器のまま続ける。
ほかの設定項目は対象にせず、これまでどおり監視を起動し直すと反映する。
"""

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ..config import Config, ConfigError
from .judge_failures import JudgeCallError

if TYPE_CHECKING:
    from .review import VideoJudge

logger = logging.getLogger(__name__)

# 判定器の名前とモデルから判定器を作る関数（既定は providers.build_judge）。
JudgeBuilder = Callable[[str, str], "VideoJudge"]


@dataclass(frozen=True)
class JudgeChoice:
    """判定に使う判定器と、判定の台帳に記録する判定器の名前（provider）とモデル。"""

    judge: "VideoJudge"
    provider: str
    model: str | None


class JudgeSource(Protocol):
    """動画ごとに、いま使う判定器を返すもの。"""

    def current(self) -> JudgeChoice: ...

    def note(self, judge_failures: int) -> None:
        """判定器の呼び出しが続けて失敗している回数を受け取る（成功すると 0）。"""
        ...


class FixedJudge:
    """起動時に選んだ判定器を使い続ける（video-review サブコマンドなど）。"""

    def __init__(self, choice: JudgeChoice) -> None:
        self.choice = choice

    def current(self) -> JudgeChoice:
        return self.choice

    def note(self, judge_failures: int) -> None:
        del judge_failures


def _default_builder(provider: str, model: str) -> "VideoJudge":
    from .providers import build_judge

    return build_judge(provider, model)


class UnavailableJudge:
    """起動時の確認に失敗した主の判定器の代わり。呼ばれるたびに確かめ直す。

    使えない間の呼び出しは JudgeCallError で失敗させ、判定器の停止として数えさせる
    （試し直しの待ち時間の伸長、予備への切り替え、JudgeWatchdog の通知）。CLI の更新などで
    使えるようになれば、それ以後は確かめた判定器をそのまま使う。
    """

    def __init__(
        self, provider: str, model: str, *, build: JudgeBuilder = _default_builder
    ) -> None:
        self.provider, self.model, self.build = provider, model, build
        self.name = provider
        self.ready: VideoJudge | None = None

    @property
    def last_usage(self) -> object:
        return getattr(self.ready, "last_usage", None)

    def _judge(self) -> "VideoJudge":
        if self.ready is not None:
            return self.ready
        try:
            judge = self.build(self.provider, self.model)
            judge.check()
        except JudgeCallError:
            raise
        except ValueError as error:
            # 文言はインストールとログインの案内だけで、外部の出力は含まない。
            raise JudgeCallError(str(error), "other", "check") from None
        logger.info("主の判定器（%s）が使えるようになりました", self.provider)
        self.ready = judge
        return judge

    def check(self) -> None:
        self._judge()

    def judge(
        self, folder: Path, prompt: str, images: Sequence[str], schema: dict[str, Any]
    ) -> object:
        return self._judge().judge(folder, prompt, images, schema)


def startup_judge(
    provider: str, model: str, *, build: JudgeBuilder = _default_builder
) -> "VideoJudge":
    """監視の起動時に主の判定器を用意する。確かめられなくても、監視を止めずに代わりを返す。"""
    try:
        judge = build(provider, model)
        judge.check()
    except ValueError as error:
        # 文言はインストールとログインの案内だけで、外部の出力は含まない。
        logger.warning(
            "主の判定器（%s）を確認できません。監視は続け、判定器は確かめ直します: %s",
            provider,
            error,
        )
        return UnavailableJudge(provider, model, build=build)
    return judge


class ReloadingJudge:
    """設定ファイルで選び直した判定器とモデルを、次の動画の判定から使う。"""

    def __init__(
        self,
        path: str | Path,
        initial: JudgeChoice,
        *,
        build: JudgeBuilder = _default_builder,
    ) -> None:
        self.path = Path(path)
        self.choice = initial
        self.build = build
        self.stamp = self._stamp()
        self.lock = threading.Lock()

    def _stamp(self) -> tuple[int, int] | None:
        try:
            status = self.path.stat()
        except OSError:
            return None
        return status.st_mtime_ns, status.st_size

    def current(self) -> JudgeChoice:
        """設定ファイルが変わっていれば読み直し、いま使う判定器を返す。"""
        with self.lock:
            stamp = self._stamp()
            # ファイルが読めないときは、消えたのか書き換え中なのか分からないので変えない。
            if stamp is None or stamp == self.stamp:
                return self.choice
            # 失敗しても、次に設定ファイルが変わるまで同じ内容を試し直さない。
            self.stamp = stamp
            self.choice = self._reload()
            return self.choice

    def _reload(self) -> JudgeChoice:
        try:
            config = Config.load(self.path)
        except (ConfigError, OSError):
            logger.warning("設定ファイルを読めないため、前の判定器で判定を続けます")
            return self.choice
        provider, model = config.review_provider, config.review_model
        if (provider, model or None) == (self.choice.provider, self.choice.model):
            return self.choice
        try:
            judge = self.build(provider, model)
            judge.check()
        except ValueError as error:
            # インストールとログインの案内だけで、外部の出力は含まない。
            logger.warning("新しい判定器を使えないため、前の判定器で判定を続けます: %s", error)
            return self.choice
        logger.info("判定器を %s（モデル: %s）に切り替えました", provider, model or "既定")
        return JudgeChoice(judge, provider, model or None)

    def note(self, judge_failures: int) -> None:
        del judge_failures


class FallbackJudges:
    """判定器の呼び出しが失敗し続けたら、予備の判定器（review.fallback）に切り替える。

    利用上限に達した判定器を待つ間も、判定を続けるためのもの。予備は設定で選んだモデル
    （書いていなければその判定器の既定のモデル）で使い、使える状態（インストールとログイン）の
    ものだけを選ぶ。RETURN_SECONDS が過ぎたら主の判定器に戻して試し、戻して最初の呼び出しが
    失敗したら、SWITCH_AFTER 回を待たずにもう一度切り替える。利用上限が続く主の判定器を毎回
    SWITCH_AFTER 回呼ぶと、待ち時間が伸び、1時間あたりの呼び出しの枠（review.max_per_hour）も
    使って、通知が遅れるため。
    """

    # この回数だけ続けて失敗したら、次の判定器に切り替える。
    SWITCH_AFTER = 3
    # 予備に切り替えてから、主の判定器に戻して試すまでの秒数。
    RETURN_SECONDS = 3600.0

    def __init__(
        self,
        primary: JudgeSource,
        providers: Sequence[tuple[str, str]],
        *,
        build: JudgeBuilder = _default_builder,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.primary, self.providers = primary, tuple(providers)
        self.build, self.clock = build, clock
        # いま使っている判定器の位置（0 は主、1 以降は providers の順）と、予備の判定器。
        self.position = 0
        self.spare: JudgeChoice | None = None
        self.return_at = float("inf")
        # 予備から主の判定器に戻して、まだ一度も成功していない間は True。
        self.trial = False
        self.lock = threading.Lock()

    def current(self) -> JudgeChoice:
        with self.lock:
            if self.spare is not None and self.clock() >= self.return_at:
                logger.info("主の判定器に戻して試します")
                self.position, self.spare = 0, None
                self.trial = True
            return self.spare or self.primary.current()

    def note(self, judge_failures: int) -> None:
        self.primary.note(judge_failures)
        with self.lock:
            if judge_failures == 0:
                self.trial = False
                return
            if judge_failures < self.SWITCH_AFTER and not self.trial:
                return
            provider = self._switch()
        if provider is None:
            logger.warning("予備の判定器も失敗したため、主の判定器に戻します")
        else:
            logger.warning(
                "判定器の呼び出しが続けて失敗したため、予備の判定器（%s）に切り替えます",
                provider,
            )

    def skip_primary(self) -> bool:
        """主の判定器を使えないとき、使える最初の予備から判定を始める。始められたら True。"""
        with self.lock:
            provider = self._switch()
        if provider is None:
            logger.warning("予備の判定器も使えません。判定器が使えるようになるまで確かめ直します")
            return False
        logger.warning("主の判定器を使えないため、予備の判定器（%s）から判定を始めます", provider)
        return True

    def _switch(self) -> str | None:
        """いまの次の使える判定器に切り替え、その名前を返す。一巡したら主に戻して None。"""
        count = len(self.providers) + 1
        for step in range(1, count):
            position = (self.position + step) % count
            if position == 0:
                break
            provider, model = self.providers[position - 1]
            try:
                judge = self.build(provider, model)
                judge.check()
            except ValueError:
                continue
            self.position, self.spare = position, JudgeChoice(judge, provider, model or None)
            self.return_at = self.clock() + self.RETURN_SECONDS
            self.trial = False
            return provider
        self.position, self.spare = 0, None
        self.trial = False
        return None
