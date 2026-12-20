"""一緒にお出かけの間に、監視・録画・鳴き声の記録を止めることを検証する。"""

from datetime import timedelta

import pytest

from poop_detector.features.outing import OutingPause, OutingSwitch
from poop_detector.records.database import events_database
from poop_detector.records.outings import Outings


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def outings(tmp_path):
    return Outings(events_database(tmp_path))


def test_switch_rereads_after_interval(outings):
    clock = FakeClock()
    switch = OutingSwitch(outings, clock=clock, interval=5)
    assert not switch.active()
    outings.start("母", None)
    # 間隔の間は、台帳を読み直さない。
    clock.now = 4.9
    assert not switch.active()
    clock.now = 5.0
    assert switch.active()
    outings.end("母")
    clock.now = 10.0
    assert not switch.active()


class FakeCollector:
    def __init__(self):
        self.calls = []

    def set_maintenance(self, paused):
        self.calls.append(paused)


class FakeSleep:
    def __init__(self):
        self.interrupts = 0

    def interrupt(self):
        self.interrupts += 1


class FakeSwitch:
    def __init__(self):
        self.value = False

    def active(self):
        return self.value


def test_pause_stops_recording_and_resumes():
    switch, collector, sleep = FakeSwitch(), FakeCollector(), FakeSleep()
    pause = OutingPause(switch, collector, sleep)
    assert pause.before_align() is False
    assert collector.calls == []
    switch.value = True
    assert pause.before_align() is True
    assert pause.before_align() is True
    # 止めるのは切り替わったときの1回だけ。
    assert collector.calls == [True]
    switch.value = False
    assert pause.before_align() is False
    assert collector.calls == [True, False]
    # 止めていた間の映像と比べないよう、睡眠の連続を切る。
    assert sleep.interrupts == 1


def test_pause_without_collector_or_sleep():
    switch = FakeSwitch()
    pause = OutingPause(switch, None, None)
    switch.value = True
    assert pause.before_align() is True
    switch.value = False
    assert pause.before_align() is False


def test_monitor_skips_frames_while_outing(tmp_path):
    """お出かけの間は、差分を判定せず、拡張にもフレームを渡さない。"""
    from support import FrameSource, SilentNotifier, spot_scene

    from poop_detector.config import Config
    from poop_detector.detection.monitoring import Monitor, MonitorExtension
    from poop_detector.detection.roi import ROI

    empty, stain = spot_scene()

    class Recorder(MonitorExtension):
        def __init__(self):
            self.frames = 0

        def on_camera_frame(self, raw, disconnected, tick):
            self.frames += 1

    class Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    switch = FakeSwitch()
    switch.value = True
    pause = OutingPause(switch, None, None)
    recorder, notifier = Recorder(), SilentNotifier()
    loop = Monitor(
        FrameSource(stain),
        ROI(0, 0, 1, 1),
        empty,
        Config(data_dir=str(tmp_path), fps=10, verify_seconds=0.1),
        notifier,
        extensions=[recorder],
        clock=Clock(),
        before_align=lambda _engine, _frame: pause.before_align(),
    )
    loop.run(30)
    assert recorder.frames == 0
    assert notifier.sent == 0
    switch.value = False
    loop.run(30)
    assert recorder.frames > 0


def test_vocal_recorder_skips_while_outing(tmp_path):
    from datetime import datetime

    from poop_detector.config import Config
    from poop_detector.experimental.vocal import Episode, VocalRecorder
    from poop_detector.records.absences import AwayMode
    from poop_detector.records.vocal_episodes import VocalEpisodes

    database = events_database(tmp_path)
    episodes = VocalEpisodes(database)
    switch = FakeSwitch()
    recorder = VocalRecorder(episodes, AwayMode(database), None, Config(), paused=switch.active)
    start = datetime(2026, 12, 20, 10).astimezone()
    episode = Episode(start, start + timedelta(seconds=30), 20.0, 30.0)
    switch.value = True
    recorder.record(episode)
    assert episodes.between(start - timedelta(hours=1), start + timedelta(hours=1)) == []


# --- GUI のサーバーの見張り ---


def test_unless_outing_skips_checks(outings):
    from poop_detector.features.outing import unless_outing

    calls = []
    check = unless_outing(outings, lambda: calls.append(1))
    check()
    outings.start("母", None)
    check()
    outings.end("母")
    check()
    assert calls == [1, 1]


class ReminderNotifier:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def send_outing_reminder(self, planned):
        self.sent.append(planned)
        return self.ok


def test_outing_reminder_once_after_planned_day(outings):
    from datetime import date, datetime

    from poop_detector.features.outing import OutingReminder

    notifier = ReminderNotifier()
    reminder = OutingReminder(outings, notifier)
    outings.start("母", date(2026, 12, 27))
    reminder.check(datetime(2026, 12, 27, 23).astimezone())
    assert notifier.sent == []
    reminder.check(datetime(2026, 12, 28, 9).astimezone())
    reminder.check(datetime(2026, 12, 28, 10).astimezone())
    assert notifier.sent == [date(2026, 12, 27)]


def test_outing_reminder_retries_when_not_sent(outings):
    from datetime import date, datetime

    from poop_detector.features.outing import OutingReminder

    notifier = ReminderNotifier(ok=False)
    reminder = OutingReminder(outings, notifier)
    outings.start("母", date(2026, 12, 27))
    reminder.check(datetime(2026, 12, 28, 9).astimezone())
    reminder.check(datetime(2026, 12, 28, 10).astimezone())
    assert len(notifier.sent) == 2


def test_toilet_notifier_outing_reminder():
    from datetime import date

    from poop_detector.notifications import ToiletNotifier

    class Capture(ToiletNotifier):
        def _deliver(self, message, *, early_alert, path=""):
            self.message, self.path = message, path
            return True

    notifier = Capture(True, "ポチ")
    assert notifier.send_outing_reminder(date(2026, 12, 27))
    assert "12月27日" in notifier.message
    assert "帰宅した" in notifier.message
    assert notifier.path == "/"
