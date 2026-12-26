"""トイレシートのイタズラ検知のテスト。"""

from types import SimpleNamespace

import numpy as np

from poop_detector.config import Config
from poop_detector.detection.difference import Observation
from poop_detector.detection.monitoring import FrameView
from poop_detector.experimental.sheet_mischief import SheetMischiefExtension
from poop_detector.features.dog import DogState
from poop_detector.notifications import ToiletNotifier


class Messages(ToiletNotifier):
    def __init__(self):
        super().__init__(True, "ポチ")
        self.messages = []

    def _deliver(self, message, *, early_alert, path=""):
        self.messages.append((message, path))
        return True


def test_mischief_message_asks_to_check_the_sheet():
    notifier = Messages()
    assert notifier.send_sheet_mischief()
    message, path = notifier.messages[0]
    assert message == (
        "ポチのトイレのシートが荒らされたようです。誤食しないよう、シートを確認してください。"
    )
    assert path == "/"


def test_tray_lost_message_guides_to_record_the_sheet_change():
    notifier = Messages()
    assert notifier.send_tray_lost()
    message, path = notifier.messages[0]
    assert message == (
        "ポチのトイレのトレーを見失っています。シートを交換したときは「シート交換」を記録して"
        "ください。交換していなければ、荒らされていないか確認してください。"
    )
    assert path == "/care#sheet"


IMAGE = np.zeros((4, 4, 3), np.uint8)
CONFIG = Config(sheet_mischief=True, sheet_mischief_seconds=60)


class Recorder:
    """送信を数え、accept の値を返す通知。"""

    def __init__(self, accept=True):
        self.accept = accept
        self.sent = []

    @property
    def calls(self):
        return len(self.sent)

    def send_sheet_mischief(self):
        self.sent.append("mischief")
        return self.accept

    def send_tray_lost(self):
        self.sent.append("tray_lost")
        return self.accept


def dog_state(on_roi, error=False):
    return DogState(
        present=on_roi, on_roi=on_roi, transition=None, boxes=[], inference_ms=0.0, error=error
    )


def setup(accept=True):
    dog = SimpleNamespace(state=None)
    notifier = Recorder(accept)
    return SheetMischiefExtension(dog, CONFIG, notifier), dog, notifier


def feed(ext, dog, start, end, *, on_roi=False, kind="occupied", score=0.5, error=False):
    """start 秒から end 秒の手前まで、1秒ごとに同じ観測を流す。"""
    for tick in range(start, end):
        dog.state = dog_state(on_roi, error)
        observation = Observation(kind, score)
        ext.on_frame(FrameView(IMAGE, IMAGE, IMAGE, None, observation, float(tick)))


def test_mess_left_after_dog_exit_is_notified_once():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 70)
    assert notifier.calls == 0
    feed(ext, dog, 70, 71)
    assert notifier.sent == ["mischief"]
    feed(ext, dog, 71, 200)
    assert notifier.calls == 1


def test_change_starting_long_after_exit_is_ignored():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 50, kind="empty", score=0.0)
    feed(ext, dog, 50, 200)
    assert notifier.calls == 0


def test_small_edge_occupied_is_not_mischief():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 200, score=0.05)
    assert notifier.calls == 0


def test_unstable_counts_as_large_change():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 71, kind="unstable", score=0.9)
    assert notifier.calls == 1


def test_dog_on_tray_never_notifies():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 300, on_roi=True)
    assert notifier.calls == 0


def test_fixed_sheet_rearms_for_next_mischief():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 71)
    feed(ext, dog, 71, 102, kind="empty", score=0.0)  # 空が30秒続く
    feed(ext, dog, 102, 107, on_roi=True)
    feed(ext, dog, 107, 167)
    assert notifier.calls == 1
    feed(ext, dog, 167, 168)
    assert notifier.calls == 2


def test_sheet_not_fixed_long_enough_does_not_rearm():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 71)
    feed(ext, dog, 71, 100, kind="empty", score=0.0)  # 空が29秒だけ
    feed(ext, dog, 100, 105, on_roi=True)
    feed(ext, dog, 105, 300)
    assert notifier.calls == 1


def test_failed_send_retries_after_interval():
    ext, dog, notifier = setup(accept=False)
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 71)
    assert notifier.calls == 1
    feed(ext, dog, 71, 130)
    assert notifier.calls == 1
    feed(ext, dog, 130, 131)
    assert notifier.calls == 2
    notifier.accept = True
    feed(ext, dog, 131, 191)
    assert notifier.calls == 3
    feed(ext, dog, 191, 400)
    assert notifier.calls == 3


def test_interrupt_keeps_the_count_and_notified():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 40)
    ext.on_interrupt()
    feed(ext, dog, 40, 71)
    assert notifier.calls == 1
    feed(ext, dog, 71, 100, kind="empty", score=0.0)
    ext.on_interrupt()  # 空の続きは途切れる
    feed(ext, dog, 100, 120, kind="empty", score=0.0)
    feed(ext, dog, 120, 125, on_roi=True)
    feed(ext, dog, 125, 300)
    assert notifier.calls == 1


def test_dog_returning_restarts_the_count():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 40)
    feed(ext, dog, 40, 45, on_roi=True)
    feed(ext, dog, 45, 105)
    assert notifier.calls == 0
    feed(ext, dog, 105, 106)
    assert notifier.calls == 1


def test_short_lighting_change_after_exit_is_not_mischief():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 30, kind="unstable", score=0.9)
    feed(ext, dog, 30, 200, kind="empty", score=0.0)
    assert notifier.calls == 0


def test_no_notice_without_seeing_the_dog_leave():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 300)
    assert notifier.calls == 0


def test_inference_error_does_nothing():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, on_roi=True)
    feed(ext, dog, 10, 130, error=True)
    assert notifier.calls == 0
    dog_less, _, quiet = setup()
    dog_less.on_frame(FrameView(IMAGE, IMAGE, IMAGE, None, Observation("occupied", 0.5), 0.0))
    assert quiet.calls == 0


def lose(ext, start, end):
    """カメラの映像は届くのに、トレーの位置合わせに失敗し続ける。"""
    for tick in range(start, end):
        ext.on_camera_frame(IMAGE, False, float(tick))
        ext.on_interrupt()


def test_tray_lost_for_seconds_is_notified():
    ext, dog, notifier = setup()
    feed(ext, dog, 0, 10, kind="empty", score=0.0)
    lose(ext, 10, 70)
    assert notifier.calls == 0
    lose(ext, 70, 71)
    assert notifier.sent == ["tray_lost"]
    lose(ext, 71, 300)
    assert notifier.calls == 1


def test_tray_lost_from_start_is_notified():
    ext, _, notifier = setup()
    lose(ext, 0, 71)
    assert notifier.calls == 1


def test_tray_found_again_resets_loss():
    ext, dog, notifier = setup()
    lose(ext, 10, 60)
    feed(ext, dog, 60, 61, kind="empty", score=0.0)
    lose(ext, 61, 111)
    assert notifier.calls == 0


def test_tray_loss_notice_rearms_after_sheet_fixed():
    ext, dog, notifier = setup()
    lose(ext, 0, 61)
    assert notifier.calls == 1
    feed(ext, dog, 61, 90, kind="empty", score=0.0)
    lose(ext, 90, 200)
    assert notifier.calls == 1
    feed(ext, dog, 200, 231, kind="empty", score=0.0)
    lose(ext, 231, 291)
    assert notifier.calls == 1
    lose(ext, 291, 292)
    assert notifier.calls == 2


def test_disconnection_is_not_tray_loss():
    ext, _, notifier = setup()
    for tick in range(0, 120):
        ext.on_camera_frame(None, tick % 2 == 0, float(tick))
        ext.on_interrupt()
    assert notifier.calls == 0
    lose(ext, 120, 179)
    assert notifier.calls == 0


def build(tmp_path, **settings):
    from poop_detector.detection.roi import ROI
    from poop_detector.features.monitoring import standard_extensions

    config = Config(
        data_dir=str(tmp_path),
        sheet_enabled=False,
        digest_enabled=False,
        night_enabled=False,
        **settings,
    )
    return standard_extensions(
        ROI(0, 0, 1, 1), IMAGE, config, Recorder(), None, dog_observer=SimpleNamespace()
    )


def test_standard_extensions_add_mischief_after_dog(tmp_path):
    from poop_detector.features.monitoring import DogExtension

    built = build(tmp_path, sheet_mischief=True)
    kinds = [type(item) for item in built]
    position = kinds.index(SheetMischiefExtension)
    assert kinds[position - 1] is DogExtension
    assert built[position].dog is built[position - 1]


def test_standard_extensions_skip_mischief_by_default(tmp_path):
    assert not any(isinstance(item, SheetMischiefExtension) for item in build(tmp_path))
