"""犬が離れた後もトイレシートが荒れたままなら知らせる監視の拡張（実験的）。"""

import logging
from typing import Protocol

from ..config import Config
from ..detection.monitoring import FrameView, MonitorExtension
from ..features.dog import DogState

logger = logging.getLogger(__name__)

# 犬がトレーを離れてからこの秒数より後に始まった変化は、人の片付けなどとみなして数えない。
START_WINDOW = 30.0
# 空がこの秒数続いたら、シートが直ったとみなして次のイタズラに備える。
RESET_SECONDS = 30.0
# 送れなかったときは、この秒数をあけて送り直す。
RETRY_SECONDS = 60.0


class MischiefNotifier(Protocol):
    """シートのイタズラを知らせる通知先。"""

    def send_sheet_mischief(self) -> bool: ...


class DogStateSource(Protocol):
    """犬の検出結果を持つもの（DogExtension）。"""

    state: DogState | None


class SheetMischiefExtension(MonitorExtension):
    """犬がトレーにいないのに大きな変化が続いたら、一度だけ知らせる。"""

    def __init__(self, dog: DogStateSource, config: Config, notifier: MischiefNotifier) -> None:
        self.dog, self.config, self.notifier = dog, config, notifier
        # 犬がトレーに重なっていた最後の時刻。
        self.last_on_roi: float | None = None
        # 大きな変化が続き始めた時刻と、空が続き始めた時刻。
        self.since: float | None = None
        self.empty_since: float | None = None
        self.notified = False
        self.attempted_at: float | None = None

    def on_interrupt(self) -> None:
        # 途切れの前後で荒れたままなら知らせたいので、大きな変化の続きは残す。
        # 直ったかどうかは確かめられないので、空の続きだけを切る。
        self.empty_since = None

    def on_frame(self, view: FrameView) -> None:
        state, tick = self.dog.state, view.tick
        if state is None or state.error:
            return
        if state.on_roi:
            self.last_on_roi, self.since, self.empty_since = tick, None, None
            return
        observation = view.observation
        large = observation.kind == "unstable" or (
            observation.kind == "occupied" and observation.score >= self.config.occupied_ratio
        )
        if not large:
            self.since = None
        elif self.since is None:
            self.since = tick
        if observation.kind != "empty":
            self.empty_since = None
        else:
            if self.empty_since is None:
                self.empty_since = tick
            if tick - self.empty_since >= RESET_SECONDS:
                self.notified, self.attempted_at = False, None
        if (
            self.since is not None
            and self.last_on_roi is not None
            and self.since - self.last_on_roi <= START_WINDOW
            and tick - self.since >= self.config.sheet_mischief_seconds
            and self._notify(tick)
        ):
            logger.info(
                "シートのイタズラを知らせました（%.0f秒続いた、変化の割合 %.2f）",
                tick - self.since,
                observation.score,
            )

    def _notify(self, tick: float) -> bool:
        """未通知で再送の間隔を満たせば送る。送れたら True を返す。"""
        if self.notified or (
            self.attempted_at is not None and tick - self.attempted_at < RETRY_SECONDS
        ):
            return False
        self.attempted_at = tick
        self.notified = self.notifier.send_sheet_mischief()
        return self.notified
