"""判定前のふるい分けに使う指標の記録と評価を検証する。"""

import cv2
import numpy as np
import pytest

from poop_detector.detection.roi import ROI
from poop_detector.detection.scene import save_baseline, scene_signature
from poop_detector.experimental.screening import (
    SAMPLE_SECONDS,
    Screening,
    ScreeningCost,
    summarize,
)
from poop_detector.features.dog import ScoredBox
from poop_detector.main import main
from poop_detector.video import benchmark_sets
from poop_detector.video.clip_labels import ClipLabel
from poop_detector.video.clip_reviews import Assessment
from poop_detector.video.clips import ClipStore

ROI_CENTER = ROI(0.25, 0.25, 0.5, 0.5)
SHAPE = (100, 100, 3)
ON_TRAY = (35, 35, 55, 55)
AWAY = (0, 0, 12, 12)


def frames(*scores, box=ON_TRAY):
    """1/3秒ごとの観測。None は位置合わせの失敗、0 は犬なし。"""
    for index, score in enumerate(scores):
        if score is None:
            yield index * SAMPLE_SECONDS, None
        else:
            yield index * SAMPLE_SECONDS, [ScoredBox(box, score)] if score else []


def test_low_confidence_frames_on_the_tray_are_counted_and_join_the_stay():
    # 立っている間（0.8）は確信度が高く、かがむと 0.3 に下がる。
    result = summarize(frames(0.8, 0.8, 0.3, 0.3, 0.3, 0.8, 0, 0.8), ROI_CENTER, SHAPE, 0.4)

    assert result.sampled == 8
    assert (result.tray_frames, result.weak_tray_frames) == (4, 3)
    # しきい値で数えると、かがんだ1秒あまりで滞在が切れる。低い確信度も含めると続いている
    # （1コマだけの途切れはつなぐ）。
    assert result.tray_seconds == pytest.approx(3 * SAMPLE_SECONDS)
    assert result.weak_tray_seconds == pytest.approx(8 * SAMPLE_SECONDS)
    assert result.unaligned == 0


def test_dogs_away_from_the_tray_and_alignment_failures_are_not_a_stay():
    away = summarize(frames(0.9, 0.9, box=AWAY), ROI_CENTER, SHAPE, 0.4)
    assert (away.tray_frames, away.weak_tray_frames, away.weak_tray_seconds) == (0, 0, 0)

    broken = summarize(frames(0.3, None, 0.3), ROI_CENTER, SHAPE, 0.4)
    assert broken.unaligned == 1
    assert broken.weak_tray_frames == 2
    # 1秒までの途切れはつなぐ。それより長く途切れたら、別の滞在とする。
    assert broken.weak_tray_seconds == pytest.approx(3 * SAMPLE_SECONDS)
    apart = summarize(frames(0.3, None, None, None, 0.3), ROI_CENTER, SHAPE, 0.4)
    assert apart.weak_tray_seconds == pytest.approx(SAMPLE_SECONDS)


def test_trajectory_features_use_low_confidence_positions_too():
    observations = [
        (index * SAMPLE_SECONDS, [ScoredBox((30 + index * 4, 35, 50 + index * 4, 55), 0.3)])
        for index in range(5)
    ]
    result = summarize(observations, ROI_CENTER, SHAPE, 0.4)
    assert result.located == 5
    assert result.path_length > 0
    assert result.stop_seconds == 0


def test_store_saves_screenings_and_lists_unscreened_clips(tmp_path):
    clips = ClipStore(tmp_path)
    first, second = clips.request(), clips.request()
    for clip in (first, second):
        clips.update(clip, status="ready", path=f"clips/{clip}.mp4", scene_signature="scene")
    screening = Screening(9, 4, 3, 1.0, 2.0, 0, 5, 1.5, 3.0, 0.5)

    assert clips.screenings.save(first, screening)
    assert not clips.screenings.save("missing", screening)

    saved = clips.screenings.get(first)
    assert saved is not None
    assert (saved["weak_tray_frames"], saved["weak_tray_seconds"]) == (3, 2.0)
    # 所要時間と推論の回数は、渡したときだけ残す。
    assert (saved["elapsed_seconds"], saved["predictions"]) == (None, None)
    assert clips.screenings.save(first, screening, cost=ScreeningCost(12.5, 80))
    saved = clips.screenings.get(first)
    assert saved is not None
    assert (saved["elapsed_seconds"], saved["predictions"]) == (12.5, 80)
    assert saved["version"] >= 1
    assert [row["id"] for row in clips.screenings.targets({"scene", "old"}, 10)] == [second]
    assert [row["id"] for row in clips.screenings.targets({"scene"}, 10, first)] == [first]
    assert clips.screenings.targets({"other"}, 10) == []


def test_cli_records_screenings_without_judging_or_labeling(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data"
    frame = np.full((76, 100, 3), 150, np.uint8)
    roi = ROI(0, 0, 1, 1)
    root.mkdir()
    roi.save(root / "roi.json")
    save_baseline(root / "baseline/empty.png", frame, roi)
    clips = ClipStore(root)
    clip_id = clips.request()
    relative = f"clips/{clip_id}.mp4"
    writer = cv2.VideoWriter(str(root / relative), cv2.VideoWriter_fourcc(*"mp4v"), 3, (100, 76))
    assert writer.isOpened()
    for _ in range(6):
        writer.write(frame)
    writer.release()
    clips.update(
        clip_id,
        status="ready",
        path=relative,
        source="dog_visit",
        scene_signature=scene_signature(frame, roi),
    )
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {root}\n")
    created = []

    class DogDetector:
        def __init__(self, directory, confidence=0.4):
            created.append(confidence)

        def predict_scored(self, image):
            return [ScoredBox((40, 30, 60, 50), 0.3)]

    monkeypatch.setattr("poop_detector.features.dog.DogDetector", DogDetector)
    assert main(["--config", str(config), "video-screening", "--clip", clip_id]) == 0

    # 低い確信度まで拾える検出器を作る。
    assert created
    assert created[0] < 0.4
    saved = clips.screenings.get(clip_id)
    assert saved is not None
    assert saved["weak_tray_frames"] == saved["sampled"] > 0
    assert saved["tray_frames"] == 0
    assert clips.assessments.get(clip_id) is None
    assert clips.get(clip_id)["label"] is None
    assert clip_id in capsys.readouterr().out


def test_cli_evaluates_endpoint_thresholds_against_fixed_human_labels(tmp_path, capsys):
    from datetime import date

    from support import add_clip

    clips = ClipStore(tmp_path / "data")
    samples = (
        ("01", "dog_visit", "none", 0.005),
        ("02", "dog_exit", "feces", 0.02),
        ("03", "dog_enter", "urine", None),
        ("04", "dog_visit", "both", 0.0),
        ("05", "detected", "urine", 0.0),
    )
    for day, source, label, change in samples:
        clip_id = add_clip(clips, f"2026-11-{day}T00:00:00+00:00", None, source=source)
        clips.assessments.save(clip_id, Assessment(label="none", endpoint_change=change))
        clips.labels.save(clip_id, ClipLabel(label))
    dataset = benchmark_sets.build(
        clips,
        name="eval",
        created_at="2026-11-12T00:00:00+00:00",
        scenes={"scene-a": "."},
        final_since=date(2026, 11, 3),
    )
    manifest = tmp_path / "eval.json"
    benchmark_sets.write_new(manifest, benchmark_sets.freeze(dataset, 1))
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {clips.root}\n")

    assert (
        main(["--config", str(config), "video-screening", "--evaluate-endpoint", str(manifest)])
        == 0
    )
    lines = capsys.readouterr().out.splitlines()
    assert "調整用\t0.5%\t2\t0\t1\t0\t0" in lines
    assert "調整用\t2%\t2\t0\t2\t1\t0" in lines
    assert "最終評価用\t0.5%\t2\t1\t1\t1\t1" in lines


def test_cli_rejects_evaluation_with_a_draft_dataset(tmp_path, capsys):
    manifest = tmp_path / "draft.json"
    dataset = benchmark_sets.Dataset("eval", "2026-11-12T00:00:00+00:00", ())
    benchmark_sets.write_new(manifest, dataset)
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {tmp_path / 'data'}\n")
    assert (
        main(["--config", str(config), "video-screening", "--evaluate-endpoint", str(manifest)])
        == 2
    )
    assert "評価セットを固定してください" in capsys.readouterr().err


def test_review_screens_each_clip_before_judging_and_survives_screening_errors(tmp_path):
    from support import ready_clip

    from poop_detector.video.clip_reviews import Assessment
    from poop_detector.video.judge_source import FixedJudge, JudgeChoice
    from poop_detector.video.review import Review

    store = ClipStore(tmp_path)
    first, second = ready_clip(store), ready_clip(store)
    for clip in (first, second):
        path = tmp_path / "clips" / f"{clip}.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"")
    order = []

    def screen(path, row):
        order.append(("screen", row["id"]))
        if row["id"] == second:
            raise ValueError("出力に含めない詳細")

    def inspect(path, row, chosen):
        order.append(("judge", row["id"]))
        return Assessment("none", "other", None, None, "排泄なし")

    class Judge:
        name = "偽の判定器"

        def check(self):
            pass

    review = Review(
        store, inspect, judges=FixedJudge(JudgeChoice(Judge(), "codex", None)), screen=screen
    )

    # ふるい分けに失敗しても、判定はそのまま続ける。
    assert review.run(limit=2) == (2, 0)
    assert sorted(order) == sorted(
        [("screen", first), ("judge", first), ("screen", second), ("judge", second)]
    )
    for clip in (first, second):
        assert order.index(("screen", clip)) < order.index(("judge", clip))


def test_screener_skips_clips_already_screened_with_this_version(tmp_path, monkeypatch):
    from poop_detector.experimental.screening import ClipScreener

    clips = ClipStore(tmp_path)
    clip_id = clips.request()
    path = tmp_path / "clips" / f"{clip_id}.mp4"
    frame = np.full((76, 100, 3), 150, np.uint8)
    path.parent.mkdir(exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 3, (100, 76))
    for _ in range(3):
        writer.write(frame)
    writer.release()
    clips.update(clip_id, status="ready", path=f"clips/{clip_id}.mp4")
    calls = []

    class DogDetector:
        def __init__(self, directory, confidence):
            calls.append("model")

        def predict_scored(self, image):
            calls.append("predict")
            return []

    monkeypatch.setattr("poop_detector.features.dog.DogDetector", DogDetector)
    screener = ClipScreener(clips.screenings, lambda row: (ROI(0, 0, 1, 1), None), tmp_path, 0.4)
    row = clips.get(clip_id)

    assert screener(path, row) is not None
    predicted = calls.count("predict")
    # 1本あたりの所要時間と推論の回数も、指標と一緒に残す（#361）。
    saved = clips.screenings.get(clip_id)
    assert saved is not None
    assert saved["predictions"] == predicted > 0
    assert saved["elapsed_seconds"] >= 0
    assert screener(path, row) is None
    assert calls.count("predict") == predicted
    # 求め直しを指定すると、同じ検出器で求め直す。
    assert screener(path, row, again=True) is not None
    assert calls.count("model") == 1
    # 求めている間に動画が整理されたら、保存せずに失敗とする。
    clips.update(clip_id, status="removed")
    with pytest.raises(OSError, match="状態"):
        screener(path, row, again=True)


def test_monitor_review_records_screenings_only_with_dog_detection(tmp_path):
    from poop_detector.commands.run import TrayScene, review_watcher
    from poop_detector.experimental.screening import ClipScreener
    from poop_detector.video.judge_source import FixedJudge, JudgeChoice

    class Collector:
        store = ClipStore(tmp_path)

    class Notifier:
        enabled = False

    roi = ROI(0, 0, 1, 1)
    initial = TrayScene(roi, np.zeros((4, 4, 3), np.uint8), None)
    judges = FixedJudge(JudgeChoice(object(), "codex", None))
    args = (Collector(), initial, {}, None, Notifier(), judges)

    assert review_watcher(*args).screen is None
    review = review_watcher(*args, screening=(tmp_path, 0.4))
    assert isinstance(review.screen, ClipScreener)
    assert review.screen.scene({"scene_signature": None}) == (roi, None)


def test_cli_reports_missing_targets_and_videos(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data"
    frame = np.full((76, 100, 3), 150, np.uint8)
    roi = ROI(0, 0, 1, 1)
    root.mkdir()
    roi.save(root / "roi.json")
    save_baseline(root / "baseline/empty.png", frame, roi)
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {root}\n")
    clips = ClipStore(root)

    assert main(["--config", str(config), "video-screening"]) == 0
    assert "動画がありません" in capsys.readouterr().out
    assert main(["--config", str(config), "video-screening", "--clip", "missing"]) == 2

    clip_id = clips.request()
    clips.update(
        clip_id,
        status="ready",
        path=f"clips/{clip_id}.mp4",
        scene_signature=scene_signature(frame, roi),
    )
    # 動画ファイルがなければ、その動画だけ失敗として数える。
    assert main(["--config", str(config), "video-screening"]) == 2
    assert clips.screenings.get(clip_id) is None


def test_frames_that_fail_tray_alignment_are_not_sent_to_the_detector(tmp_path):
    from support import write_video

    from poop_detector.experimental.screening import screen_clip

    path = tmp_path / "clip.mp4"
    write_video(path, np.full((76, 100, 3), 150, np.uint8), count=6)

    class Tracker:
        def align(self, frame):
            return None

    def predict(frame):
        raise AssertionError("位置合わせに失敗したコマを調べた")

    result = screen_clip(path, predict, ROI(0, 0, 1, 1), 0.4, tray_tracker=Tracker())
    assert result.unaligned == result.sampled > 0
    assert (result.tray_frames, result.weak_tray_seconds) == (0, 0)


def _screened(clips, source, screening, at, *, cost=None, interrupted=0):
    """ふるい分け済みの動画を1本登録し、求めた時刻を at にする。"""
    clip_id = clips.request()
    clips.update(
        clip_id,
        status="ready",
        path=f"clips/{clip_id}.mp4",
        source=source,
        interrupted=interrupted,
    )
    assert clips.screenings.save(clip_id, screening, cost=cost)
    with clips.store.connect() as db:
        db.execute(
            "UPDATE clip_screenings SET screened_at=? WHERE clip_id=?", (at.isoformat(), clip_id)
        )
    return clip_id


SHORT = Screening(200, 4, 3, 1.0, 3.0, 10, 5, 0.0, 0.0, 0.0)
LONG = Screening(300, 40, 2, 9.0, 12.0, 0, 30, 1.0, 2.0, 3.0)


def test_daily_report_sums_cost_and_short_visits_by_local_day(tmp_path):
    from datetime import datetime, timedelta, timezone

    from poop_detector.experimental.screening import ScreeningCost

    clips = ClipStore(tmp_path)
    jst = timezone(timedelta(hours=9))
    # 日本時間の 11月30日 23:30 と 12月1日 00:30。UTC ではどちらも 11月30日。
    late = datetime(2026, 11, 30, 23, 30, tzinfo=jst)
    early = datetime(2026, 12, 1, 0, 30, tzinfo=jst)
    _screened(clips, "dog_visit", SHORT, late, cost=ScreeningCost(10.0, 80))
    _screened(clips, "dog_exit", LONG, late, cost=ScreeningCost(30.0, 220))
    # 所要時間を記録する前の行。本数には数えるが、平均には入れない。
    _screened(clips, "dog_enter", SHORT, late)
    # 短い出入りの条件は、後回しと同じく犬の出入りの、中断していない動画だけ。
    _screened(clips, "detected", SHORT, early, cost=ScreeningCost(5.0, 70))
    _screened(clips, "dog_visit", SHORT, early, cost=ScreeningCost(7.0, 90), interrupted=1)
    _screened(clips, "dog_visit", SHORT, early - timedelta(days=30))

    days = clips.screenings.daily(datetime(2026, 11, 29, tzinfo=jst))

    assert [day.day.isoformat() for day in days] == ["2026-11-30", "2026-12-01"]
    first, second = days
    assert (first.clips, first.measured, first.short_visits) == (3, 2, 2)
    assert first.seconds == pytest.approx(20.0)
    assert first.predictions == pytest.approx(150.0)
    # 推論の割合は、記録のある行の推論の合計を、調べたコマの合計で割る。
    assert first.ratio == pytest.approx(300 / 500)
    assert (second.clips, second.measured, second.short_visits) == (2, 2, 0)


def test_daily_report_leaves_averages_empty_without_measurements(tmp_path):
    from datetime import UTC, datetime, timedelta

    clips = ClipStore(tmp_path)
    now = datetime.now(UTC)
    _screened(clips, "dog_visit", SHORT, now)
    (day,) = clips.screenings.daily(now - timedelta(days=1))
    assert (day.clips, day.measured) == (1, 0)
    assert (day.seconds, day.predictions, day.ratio) == (None, None, None)


def test_cli_reports_screening_cost_per_day(tmp_path, monkeypatch, capsys):
    from datetime import UTC, datetime

    from poop_detector.experimental.screening import ScreeningCost

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data"
    clips = ClipStore(root)
    now = datetime.now(UTC)
    _screened(clips, "dog_visit", SHORT, now, cost=ScreeningCost(12.5, 80))
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {root}\n")

    assert main(["--config", str(config), "video-screening", "--report", "--days", "3"]) == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0].split("\t") == [
        "日付",
        "本数",
        "時間の記録あり",
        "平均の所要時間（秒）",
        "平均の推論の回数",
        "推論したコマの割合",
        "短い出入りの条件",
    ]
    assert lines[1].split("\t")[1:] == ["1", "1", "12.5", "80.0", "40%", "1"]


@pytest.mark.parametrize("days", ["0", "366"])
def test_cli_report_rejects_out_of_range_days(tmp_path, monkeypatch, days, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {tmp_path / 'data'}\n")
    assert main(["--config", str(config), "video-screening", "--report", "--days", days]) == 2
    assert "1〜365" in capsys.readouterr().err
