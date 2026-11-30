"""判定の前のふるい分けを段階的に調べても、後回しの判定が変わらないことを検証する（#361）。"""

import logging
import shutil
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from poop_detector.detection.roi import ROI
from poop_detector.experimental.circling import sampled_frames
from poop_detector.experimental.screening import (
    COARSE_STEP,
    SAMPLE_SECONDS,
    Screening,
    measure_clip,
    near_tray,
    screen_clip,
    staged_observations,
    summarize,
)
from poop_detector.features.dog import ScoredBox
from poop_detector.video.clips import ClipStore

ROI_CENTER = ROI(0.25, 0.25, 0.5, 0.5)
SHAPE = (100, 100, 3)
ON_TRAY = (35, 35, 55, 55)
AWAY = (0, 0, 12, 12)
# トレー（25〜75）の縁に、一部だけ重なった犬。
APPROACH = (15, 40, 30, 55)


def tray_dog(boxes):
    return near_tray(boxes, ROI_CENTER, SHAPE)


class Counting:
    """コマの番号から検出を返す偽の predict。呼ばれた回数を数える。"""

    def __init__(self, truth):
        self.truth = truth
        self.calls = 0

    def __call__(self, frame):
        self.calls += 1
        return self.truth[int(frame[0])]


def clip(truth, unaligned=()):
    """1/3秒ごとのコマの列を何度でも読めるようにする。読んだ回数を数える。"""
    reads = []

    def frames():
        reads.append(1)
        for index in range(len(truth)):
            stamp = index * SAMPLE_SECONDS
            yield stamp, None if index in unaligned else np.array([index])

    return frames, reads


def fine(truth, unaligned=()):
    """いままでどおり、すべてのコマを調べた観測。"""
    return [
        (index * SAMPLE_SECONDS, None if index in unaligned else truth[index])
        for index in range(len(truth))
    ]


def staged(truth, unaligned=()):
    frames, reads = clip(truth, unaligned)
    predict = Counting(truth)
    observations = staged_observations(frames, predict, lambda boxes, shape: tray_dog(boxes))
    return observations, predict.calls, len(reads)


def found_by_coarse_scan(truth, unaligned=()):
    """トレー付近に犬のいるコマを、間が COARSE_STEP 未満のものでつないだ塊が、どれも粗い間隔の
    コマを含む。位置合わせに失敗したコマも、犬のいるコマと同じく塊をつなぐ。
    """
    hits = [i for i, boxes in enumerate(truth) if tray_dog(boxes) or i in unaligned]
    clusters: list[list[int]] = []
    for index in hits:
        if clusters and index - clusters[-1][-1] < COARSE_STEP:
            clusters[-1].append(index)
        else:
            clusters.append([index])
    return all(any(i % COARSE_STEP == 0 for i in cluster) for cluster in clusters)


def rand(generator, *bounds):
    """random.randrange と同じく、上限を含まない整数を返す。"""
    return int(generator.integers(*bounds))


def weak(box=ON_TRAY):
    return [ScoredBox(box, 0.3)]


def strong(box=ON_TRAY):
    return [ScoredBox(box, 0.8)]


def test_frames_without_a_dog_are_checked_only_once_a_second():
    truth = [[] for _ in range(225)]
    observations, calls, reads = staged(truth)

    assert observations == fine(truth)
    assert calls == len(range(0, 225, COARSE_STEP)) == 75
    assert reads == 1


def test_frames_around_a_detection_are_checked_every_third_of_a_second():
    truth = [[] for _ in range(60)]
    # 3秒ほどの短い滞在。かがむと確信度が下がり、ところどころ検出が外れる。
    for index, boxes in {20: strong(), 21: weak(), 23: weak(), 24: weak(), 26: strong()}.items():
        truth[index] = boxes
    observations, calls, reads = staged(truth)

    assert observations == fine(truth)
    assert calls < len(truth)
    assert reads == 1


def test_dogs_approaching_the_tray_widen_the_search_but_distant_dogs_do_not():
    # トレーに乗りかけた犬も手がかりにする。
    truth = [[] for _ in range(30)]
    truth[9], truth[10], truth[11] = strong(APPROACH), weak(), weak()
    observations, _, _ = staged(truth)
    assert observations == fine(truth)

    # トレーから離れた犬（サークルの中を歩き回る犬）では、細かく調べない。
    distant = [strong(AWAY) for _ in range(30)]
    observations, calls, _ = staged(distant)
    assert calls == 10
    # 離れた犬は指標に使わないので、指標はすべてのコマを調べたときと同じ。
    assert summarize(observations, ROI_CENTER, SHAPE, 0.4) == summarize(
        fine(distant), ROI_CENTER, SHAPE, 0.4
    )


def test_near_tray_covers_every_box_the_metrics_use():
    generator = np.random.default_rng(127)
    for _ in range(2000):
        x1, y1 = rand(generator, 0, 95), rand(generator, 0, 95)
        box = (x1, y1, rand(generator, x1 + 1, 100), rand(generator, y1 + 1, 100))
        used = summarize([(0.0, [ScoredBox(box, 0.3)])], ROI_CENTER, SHAPE, 0.4)
        if used.weak_tray_frames or used.located:
            assert tray_dog([ScoredBox(box, 0.3)])


def test_search_goes_back_beyond_the_buffer_by_reading_the_clip_again():
    truth = [[] for _ in range(40)]
    # 粗い間隔のコマ（15・18・21）は検出が外れ、24 で初めて見つかる。手前へ1コマずつたどる。
    for index in (14, 16, 17, 19, 20, 22, 23, 24):
        truth[index] = weak()
    observations, calls, reads = staged(truth)

    assert observations == fine(truth)
    assert reads > 1
    assert calls < len(truth)


def test_alignment_failures_are_kept_and_not_predicted():
    # 犬がトレーの縁を隠すと位置合わせに失敗する。失敗したコマでも探索を途切れさせない。
    truth = [weak() if 10 <= index < 20 else [] for index in range(30)]
    unaligned = {12, 15, 16}
    frames, _ = clip(truth, unaligned)

    def predict(frame):
        assert int(frame[0]) not in unaligned
        return truth[int(frame[0])]

    def found(boxes, shape):
        return tray_dog(boxes)

    assert staged_observations(frames, predict, found) == fine(truth, unaligned)


def test_random_clips_match_the_full_scan_when_each_visit_meets_a_coarse_frame():
    generator = np.random.default_rng(361)
    checked = 0
    for _ in range(1000):
        length = rand(generator, 30, 120)
        truth = [[] for _ in range(length)]
        for _ in range(rand(generator, 0, 4)):
            start = rand(generator, length)
            for index in range(start, min(length, start + rand(generator, 1, 25))):
                # 滞在の中でも、ところどころ検出が外れる。
                if generator.random() < 0.7:
                    choices = [weak(), strong(), weak(AWAY), strong(APPROACH)]
                    truth[index] = choices[rand(generator, len(choices))]
        unaligned = {i for i in range(length) if generator.random() < 0.05}
        observations, calls, _ = staged(truth, unaligned)
        full = fine(truth, unaligned)
        # 見落とすことはあっても、ないものを検出したことにはしない。
        assert all(
            got in ([], want) for (_, got), (_, want) in zip(observations, full, strict=True)
        )
        if not found_by_coarse_scan(truth, unaligned):
            continue
        assert summarize(observations, ROI_CENTER, SHAPE, 0.4) == summarize(
            full, ROI_CENTER, SHAPE, 0.4
        )
        assert calls <= length - len(unaligned)
        checked += 1
    assert checked > 100


def test_a_glimpse_between_coarse_frames_is_missed():
    # 前後1秒に犬が一度も検出されない、1秒未満の検出だけは見落とす（段階的に調べる代わりの割り切り）。
    truth = [[] for _ in range(30)]
    truth[10], truth[11] = weak(), weak()
    observations, _, _ = staged(truth)

    missed = summarize(observations, ROI_CENTER, SHAPE, 0.4)
    full = summarize(fine(truth), ROI_CENTER, SHAPE, 0.4)
    assert (full.weak_tray_frames, missed.weak_tray_frames) == (2, 0)
    assert missed.weak_tray_seconds == 0
    assert (missed.sampled, missed.unaligned) == (full.sampled, full.unaligned)


# ---- 録画と同じ大きさの人工の動画で、後回しの判定を前後で比べる ----

WIDTH, HEIGHT, FPS = 1280, 720, 5
VIDEO_ROI = ROI(0.3, 0.3, 0.4, 0.4)
TRAY_BOX = (540, 300, 740, 420)
AWAY_BOX = (40, 40, 240, 160)


def visit_plan(kind):
    """秒ごとの犬の見え方（None：いない、"strong"・"weak"：トレーの上、"away"：トレーの外）。"""

    def plan(seconds):
        if kind == "short":
            # サークルの中にずっといて、トレーに3秒ほど乗り、すぐ離れる。
            if 21.5 <= seconds < 24.5:
                return "weak" if round(seconds * FPS) in (110, 116) else "strong"
            return "away"
        if kind == "long" and 10 <= seconds < 40:
            return "strong" if int(seconds) % 3 else "weak"
        return None

    return plan


def draw(kind):
    plan = visit_plan(kind)

    def make(index, width, height):
        frame = np.full((height, width, 3), 40, np.uint8)
        state = plan(index / FPS)
        if state is not None:
            x1, y1, x2, y2 = AWAY_BOX if state == "away" else TRAY_BOX
            frame[y1:y2, x1:x2] = 130 if state == "weak" else 230
        return frame

    return make


def video_predict(frame):
    """明るい塊を犬とみなす偽の検出器。明るさで確信度を変える。"""
    mask = frame[..., 1] > 90
    if not mask.any():
        return []
    ys, xs = np.nonzero(mask)
    score = 0.8 if frame[mask].mean() > 180 else 0.3
    return [ScoredBox((int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())), score)]


def deferred(tmp_path, screening: Screening) -> bool:
    """短い出入りとして後回しにする条件（clip_reviews の SQL）に当てはまるか。"""
    store = ClipStore(tmp_path)
    now = datetime.now(UTC)
    ids = []
    for offset in (0, 1):
        clip_id = store.request()
        store.update(
            clip_id,
            status="ready",
            path=f"clips/{clip_id}.mp4",
            source="dog_visit",
        )
        with store.store.connect() as db:
            db.execute(
                "UPDATE clips SET requested_at=? WHERE id=?",
                ((now + timedelta(seconds=offset)).isoformat(), clip_id),
            )
        ids.append(clip_id)
    assert store.screenings.save(ids[0], screening)
    since = (now - timedelta(minutes=1)).isoformat()
    order = store.assessments.pending(2, since, short_screened_since=since)
    return [row["id"] for row in order] == [ids[1], ids[0]]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg がありません")
@pytest.mark.parametrize(("kind", "defers"), [("short", True), ("long", False), ("none", False)])
def test_staged_screening_keeps_the_deferral_of_synthetic_clips(tmp_path, caplog, kind, defers):
    from support import write_h264_video

    path = tmp_path / "clip.mp4"
    write_h264_video(path, 60 * FPS, fps=FPS, width=WIDTH, height=HEIGHT, make=draw(kind))
    full_observations = [
        (stamp, None if frame is None else video_predict(frame))
        for stamp, frame in sampled_frames(path)
    ]
    full = summarize(full_observations, VIDEO_ROI, (HEIGHT, WIDTH, 3), 0.4)
    calls = []

    def predict(frame):
        calls.append(1)
        return video_predict(frame)

    with caplog.at_level(logging.DEBUG, logger="poop_detector.experimental.screening"):
        result = screen_clip(path, predict, VIDEO_ROI, 0.4)

    assert result == full
    measured, cost = measure_clip(path, video_predict, VIDEO_ROI, 0.4)
    assert measured == full
    assert cost.predictions == len(calls)
    assert cost.seconds > 0
    assert deferred(tmp_path / "full", full) is defers
    assert deferred(tmp_path / "staged", result) is defers
    assert len(calls) < full.sampled
    if kind != "long":
        # トレーから離れた犬しかいない間は、1秒ごとにしか推論しない。
        assert len(calls) <= -(-full.sampled // COARSE_STEP) + 12
    # 1本あたりの所要時間と内訳を debug ログに出す。
    message = caplog.text
    assert f"コマ {full.sampled}" in message
    assert f"推論 {len(calls)}回" in message
    for part in ("取り出し", "位置合わせ", "推論", "集計"):
        assert part in message
