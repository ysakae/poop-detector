"""基準画像との差分による候補・遮蔽・不安定の判定を検証する。"""

import numpy as np
import pytest
from support import spot_scene

from poop_detector.detection.difference import Detector


def test_detection_small_object_and_illumination():
    baseline, changed = spot_scene()
    detector = Detector(baseline)
    assert detector.analyze(baseline).kind == "empty"
    assert detector.analyze(changed).kind == "candidate"
    assert detector.analyze(np.full_like(baseline, 150)).kind == "unstable"


def test_occlusion_is_not_feces():
    baseline, _ = spot_scene()
    changed = baseline.copy()
    changed[30:170, 30:170] = 10
    assert Detector(baseline).analyze(changed).kind == "occupied"


def test_resolution_mismatch_rejected():
    baseline, _ = spot_scene()
    with pytest.raises(ValueError, match="解像度が異なります"):
        Detector(baseline).analyze(baseline[:100])


def test_color_planes_are_contiguous():
    # 連続していないビューを cv2.absdiff に渡すと、1フレームの判定が百倍以上遅くなる。
    baseline, _ = spot_scene()
    planes = Detector.color(baseline)
    assert planes.shape == (*baseline.shape[:2], 2)
    assert planes.flags.c_contiguous


def test_color_only_change_is_candidate():
    baseline, _ = spot_scene()
    changed = baseline.copy()
    # 明るさをほぼ変えずに色だけを変えた小さな四角
    changed[80:100, 80:100] = (150, 200, 230)
    assert Detector(baseline, threshold=60).analyze(changed).kind == "candidate"
