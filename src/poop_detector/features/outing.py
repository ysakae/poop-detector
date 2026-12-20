"""一緒にお出かけ（家族も犬も家にいない間）に、監視と記録を止める。

犬がいないので、差分検知・録画・自動判定・記録・通知はどれも無駄になる。カメラは読み続け、
ライブ映像と監視の稼働状態（ハートビート）だけを保つ。
"""

import logging
import threading
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Protocol

from ..records.outings import Outings

logger = logging.getLogger(__name__)

# お出かけの台帳を読み直す間隔（秒）。監視のループは毎秒数回呼ぶので、毎回は読まない。
CHECK_SECONDS = 5.0


class OutingState(Protocol):
    """いまお出かけ中か。"""

    def active(self) -> bool: ...


class OutingSwitch:
    """お出かけ中かを、interval 秒ごとに台帳から読み直して返す。監視と音声のスレッドで共有する。"""

    def __init__(
        self,
        outings: Outings,
        *,
        clock: Callable[[], float] = time.monotonic,
        interval: float = CHECK_SECONDS,
    ) -> None:
        self.outings, self.clock, self.interval = outings, clock, interval
        self.lock = threading.Lock()
        self.checked_at: float | None = None
        self.value = False

    def active(self) -> bool:
        with self.lock:
            now = self.clock()
            if self.checked_at is None or now - self.checked_at >= self.interval:
                self.value = self.outings.current() is not None
                self.checked_at = now
            return self.value


class Maintenance(Protocol):
    """録画の保守中の切り替え（video.recording.ClipCollector）。"""

    def set_maintenance(self, paused: bool) -> None: ...


class Interruptible(Protocol):
    """連続の判定を切れるもの（features.sleep.SleepRecorder）。"""

    def interrupt(self) -> None: ...


class OutingPause:
    """監視のフレーム境界（Monitor の before_align）で、お出かけの間は判定と録画を止める。

    before_align が True を返す間、Monitor は位置合わせ・差分・拡張の呼び出しを行わない。
    録画は保守中にして、止めている間のコマを動画に含めない。再開したら睡眠の連続を切る
    （トレー交換と同じく、止めていた間の映像と比べないため）。
    """

    def __init__(
        self,
        state: OutingState,
        collector: Maintenance | None,
        sleep: Interruptible | None,
    ) -> None:
        self.state, self.collector, self.sleep = state, collector, sleep
        self.paused = False

    def before_align(self) -> bool:
        active = self.state.active()
        if active and not self.paused:
            logger.info("一緒にお出かけの間、監視と録画を止めます（ライブ映像は続けます）")
            if self.collector is not None:
                self.collector.set_maintenance(True)
        elif not active and self.paused:
            logger.info("お出かけから戻ったので、監視と録画を再開します")
            if self.collector is not None:
                self.collector.set_maintenance(False)
            if self.sleep is not None:
                self.sleep.interrupt()
        self.paused = active
        return active


def unless_outing(outings: Outings, check: Callable[[], None]) -> Callable[[], None]:
    """GUI のサーバーの見張りの check を、お出かけの間だけ呼ばないようにする。

    監視の停止・いつもとの違い・夜間のまとめは、犬も家族もいない間は知らせても役に立たない。
    """

    def guarded() -> None:
        if outings.current() is None:
            check()

    return guarded


class OutingReminderNotifier(Protocol):
    """帰宅予定日を過ぎたことを知らせる通知先。"""

    def send_outing_reminder(self, planned: date) -> bool: ...


class OutingReminder:
    """帰宅予定日を過ぎてもお出かけのままなら、一度だけ知らせる（自動では戻さない）。"""

    def __init__(self, outings: Outings, notifier: OutingReminderNotifier) -> None:
        self.outings, self.notifier = outings, notifier

    def check(self, now: datetime) -> None:
        outing = self.outings.overdue(now)
        if outing is None or outing.planned_return is None:
            return
        # 送れなかったときは残さず、次の確認でまた試す。
        if self.notifier.send_outing_reminder(outing.planned_return):
            self.outings.mark_reminded(outing.id)
            logger.info("帰宅予定日を過ぎてもお出かけのままであることを知らせました")
