"""判定用シートのコマの取り出しが、シークせずに先頭から1回の復号で済むことを確かめる。"""

import logging
import shutil

import cv2
import numpy as np
import pytest
from support import write_h264_video

from poop_detector.detection.roi import ROI
from poop_detector.video import review

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg が必要です")

# 実際の録画と同じ 1280×720・5fps・キーフレームが0秒と50秒だけ（keyint 250）の約73秒の動画。
FRAMES = 363
DURATION = FRAMES / 5
# シートに並べるコマの番号（write_sheets と同じ選び方）。
INDICES = [int(index) for index in np.linspace(0, FRAMES - 1, 24, dtype=int)]
# 差し替えの中から本物を開くので、差し替える前に覚えておく。
VideoCapture = cv2.VideoCapture
# CountingCapture が開いた動画。
OPENED = []


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    path = tmp_path_factory.mktemp("recording") / "clip.mp4"
    write_h264_video(path, FRAMES)
    return path


@pytest.fixture(scope="module")
def seeked(recording):
    """改善前の取り出し方（コマごとにシークして読む）で得た、コマの番号ごとの画像。"""
    capture = VideoCapture(str(recording))
    try:
        frames = {}
        for index in INDICES:
            capture.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = capture.read()
            assert ok
            frames[index] = frame
        return frames
    finally:
        capture.release()


class CountingCapture:
    """本物の VideoCapture を包み、シークと復号の回数を数える。"""

    def __init__(self, path, frame_count=None):
        self.capture = VideoCapture(path)
        self.frame_count = frame_count
        self.seeks = 0
        self.decoded = 0
        OPENED.append(self)

    def get(self, prop):
        if prop == cv2.CAP_PROP_FRAME_COUNT and self.frame_count is not None:
            return self.frame_count
        return self.capture.get(prop)

    def set(self, prop, value):
        if prop == cv2.CAP_PROP_POS_FRAMES:
            self.seeks += 1
        return self.capture.set(prop, value)

    def grab(self):
        self.decoded += 1
        return self.capture.grab()

    def read(self, *args):
        self.decoded += 1
        return self.capture.read(*args)

    def retrieve(self, *args):
        return self.capture.retrieve(*args)

    def release(self):
        self.capture.release()


@pytest.fixture
def counting(monkeypatch):
    OPENED.clear()
    monkeypatch.setattr(review.cv2, "VideoCapture", CountingCapture)
    return OPENED


def capture_aligned(monkeypatch):
    """位置合わせの後にタイルへ渡したコマ（フル解像度）を集める。"""
    seen = []
    tile = review._sheet_tile

    def record(frame, *args, **kwargs):
        seen.append(frame.copy())
        return tile(frame, *args, **kwargs)

    monkeypatch.setattr(review, "_sheet_tile", record)
    return seen


def test_frames_match_the_seeking_reader_pixel_for_pixel(tmp_path, recording, seeked, monkeypatch):
    seen = capture_aligned(monkeypatch)

    sheets = review.write_sheets(recording, tmp_path / "frames.jpg", ROI(0, 0, 1, 1), DURATION)

    assert sheets.timestamps == [round(index / 5, 2) for index in INDICES]
    assert len(seen) == 24
    for frame, index in zip(seen, INDICES, strict=True):
        assert np.array_equal(frame, seeked[index])


def test_frames_are_decoded_once_from_the_start(tmp_path, recording, counting, caplog):
    caplog.set_level(logging.DEBUG, logger=review.__name__)

    review.write_sheets(recording, tmp_path / "frames.jpg", ROI(0, 0, 1, 1), DURATION)

    (capture,) = counting
    assert capture.seeks == 0
    assert capture.decoded == FRAMES
    assert f"復号{FRAMES}コマ" in caplog.text


def test_tracked_frames_keep_the_same_selection_and_timestamps(
    tmp_path, recording, seeked, monkeypatch
):
    # 位置を確認できないコマは捨て、残したコマの秒数は取り出した位置のまま。
    seen = capture_aligned(monkeypatch)
    calls = []

    class Tracker:
        def align(self, frame):
            calls.append(frame)
            return None if len(calls) % 4 == 0 else frame

    sheets = review.write_sheets(
        recording, tmp_path / "frames.jpg", ROI(0, 0, 1, 1), DURATION, tray_tracker=Tracker()
    )

    kept = [index for n, index in enumerate(INDICES) if n % 4 != 3]
    assert len(calls) == 24
    assert sheets.timestamps == [round(index / 5, 2) for index in kept]
    assert len(seen) == len(kept)
    for frame, index in zip(seen, kept, strict=True):
        assert np.array_equal(frame, seeked[index])


def test_missing_frames_at_the_end_are_an_error(tmp_path, recording, monkeypatch):
    # 動画の長さの見積もりより実際のコマが少なければ、今までどおり読めない動画として扱う。
    monkeypatch.setattr(
        review.cv2, "VideoCapture", lambda path: CountingCapture(path, frame_count=FRAMES + 50)
    )

    with pytest.raises(ValueError, match="動画の一部を読み込めません"):
        review.write_sheets(recording, tmp_path / "frames.jpg", ROI(0, 0, 1, 1), DURATION)


def test_untracked_clip_still_raises_tray_not_visible(tmp_path, recording):
    class Tracker:
        def align(self, frame):
            return None

    with pytest.raises(review.TrayNotVisibleError):
        review.write_sheets(
            recording, tmp_path / "frames.jpg", ROI(0, 0, 1, 1), DURATION, tray_tracker=Tracker()
        )
