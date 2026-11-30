"""判定器に渡す前のふるい分けに使えるかを確かめるため、動画ごとに犬検出の指標を求める。

犬はかがむと検出の確信度が下がり、監視のしきい値（dog.confidence）では見失いやすい（#127）。
低い確信度まで拾える検出器で、トレーに重なる確信度の低いコマと、それを含めた滞在時間、
軌跡の特徴量を残す。監視中の判定順の試行や、人のラベルとの比較に使う。
"""

import logging
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import cv2

from ..detection.roi import AnyROI, outline
from ..features.dog import ScoredBox, overlaps_roi
from ..features.tray_tracking import TrayTracker
from ..frames import Frame, Shape
from .circling import (
    MAX_GAP_SECONDS,
    SAMPLE_SECONDS,
    Sample,
    _single_dog_position,
    sampled_frames,
)
from .trajectory import trajectory_features

if TYPE_CHECKING:
    from ..video.clip_screenings import ScreeningStore
    from ..video.clips import ClipRow

# 指標の求め方の版。求め方を変えたら上げ、古い版の記録と混ぜて比べないようにする。
SCREENING_VERSION = 1
# 指標を求めるときの検出のしきい値。かがんだ犬の確信度（0.2〜0.4。#127）まで拾う。
WEAK_CONFIDENCE = 0.2
# 粗く調べる間隔。1/3秒ごとのコマのうち、このコマ数おき（1秒ごと）に推論する。
# トレー付近に犬が見つかったコマの前後このコマ数未満は、1/3秒ごとに調べ直す（#361）。
COARSE_STEP = 3
# 細かく調べ直すきっかけにする、トレーからの近さ。枠の中心とトレーの縁の距離を、犬の大きさ
# （枠の面積の平方根）を単位に測る。軌跡に使う犬の範囲（circling._single_dog_position）と同じ。
# サークルが狭いとトレーの周りがすぐ全域になるので、指標に使う範囲より広げない。
NEAR_TRAY_SIZES = 0.25

logger = logging.getLogger(__name__)

ScoredPredict = Callable[[Frame], list[ScoredBox]]
# 1/3秒ごとの観測。位置合わせに失敗したコマは None。
Observation = tuple[float, Sequence[ScoredBox] | None]
# 1/3秒ごとの (時刻, コマ) を先頭から読む。読み直せるよう、呼ぶたびに新しく読み始める。
Frames = Callable[[], Generator[tuple[float, Frame | None], None, None]]

__all__ = [
    "COARSE_STEP",
    "NEAR_TRAY_SIZES",
    "SAMPLE_SECONDS",
    "SCREENING_VERSION",
    "WEAK_CONFIDENCE",
    "ClipScreener",
    "Screening",
    "ScreeningCost",
    "measure_clip",
    "near_tray",
    "screen_clip",
    "staged_observations",
]


@dataclass(frozen=True)
class Screening:
    """1本の動画のふるい分けの指標。滞在と移動は秒、距離は犬の大きさを単位にする。"""

    sampled: int  # 調べたコマ数
    tray_frames: int  # しきい値以上の犬がトレーに重なったコマ数
    weak_tray_frames: int  # しきい値未満の犬だけがトレーに重なったコマ数（かがんだ合図の候補）
    tray_seconds: (
        float  # しきい値以上の犬が続けてトレーに重なった最長の時間（1秒までの途切れはつなぐ）
    )
    weak_tray_seconds: float  # 確信度の低い犬も含めた、同じ最長の時間
    unaligned: int  # トレーの位置合わせに失敗したコマ数
    located: int  # トレー付近の犬1頭の位置が分かったコマ数
    net_turning: float  # 向きの変化の合計の大きさ（ラジアン）
    path_length: float  # 見失った間を除いた移動距離
    stop_seconds: float  # 止まっていた時間


@dataclass(frozen=True)
class ScreeningCost:
    """1本の動画の指標を求めるのにかかった手間。指標とは別に、負荷の確認に使う（#361）。"""

    seconds: float  # 所要時間（取り出し・位置合わせ・推論・集計の合計）
    predictions: int  # 犬検出の推論の回数


def _longest_stay(stamps: Sequence[float], flags: Sequence[bool]) -> float:
    """True のコマが続いた最長の時間（秒）。MAX_GAP_SECONDS までの途切れはつなぐ。

    検出は1コマだけ外れることが多く、そのたびに滞在を切ると短く見積もってしまう。
    """
    longest = 0.0
    start = last = None
    for stamp, flag in zip(stamps, flags, strict=True):
        if not flag:
            continue
        if last is None or stamp - last > MAX_GAP_SECONDS + 1e-6:
            start = stamp
        last = stamp
        longest = max(longest, last - (start or 0.0) + SAMPLE_SECONDS)
    return longest


def summarize(
    observations: Iterable[Observation], roi: AnyROI, shape: Shape, confidence: float
) -> Screening:
    """観測の列から指標を求める。confidence は監視で使う検出のしきい値。"""
    stamps: list[float] = []
    strong: list[bool] = []
    weak: list[bool] = []
    unaligned = 0
    samples: list[Sample] = []
    for stamp, boxes in observations:
        stamps.append(stamp)
        if boxes is None:
            unaligned += 1
            strong.append(False)
            weak.append(False)
            continue
        scores = [scored.score for scored in boxes if overlaps_roi(scored.box, roi, shape)]
        strong.append(any(score >= confidence for score in scores))
        weak.append(bool(scores))
        position = _single_dog_position([scored.box for scored in boxes], roi, shape)
        if position is not None:
            samples.append((stamp, *position))
    features = trajectory_features(samples)
    return Screening(
        sampled=len(strong),
        tray_frames=sum(strong),
        weak_tray_frames=sum(w and not s for s, w in zip(strong, weak, strict=True)),
        tray_seconds=_longest_stay(stamps, strong),
        weak_tray_seconds=_longest_stay(stamps, weak),
        unaligned=unaligned,
        located=len(samples),
        net_turning=features["net_turning"],
        path_length=features["path_length"],
        stop_seconds=features["stop_seconds"],
    )


def near_tray(boxes: Sequence[ScoredBox], roi: AnyROI, shape: Shape) -> bool:
    """トレーに重なるか、トレーの縁から犬の大きさ NEAR_TRAY_SIZES 以内に犬がいる。

    summarize が指標に使う枠（トレーに重なる枠と、軌跡に使うトレー付近の枠）は、どれも当てはまる。
    """
    if not boxes:
        return False
    boundary = outline(roi, shape)
    for scored in boxes:
        x1, y1, x2, y2 = scored.box
        size = ((x2 - x1) * (y2 - y1)) ** 0.5
        center = ((x1 + x2) / 2, (y1 + y2) / 2)
        if cv2.pointPolygonTest(boundary, center, True) >= -NEAR_TRAY_SIZES * size:
            return True
        if overlaps_roi(scored.box, roi, shape):
            return True
    return False


def staged_observations(
    frames: Frames,
    predict: ScoredPredict,
    found: Callable[[Sequence[ScoredBox], Shape], bool],
) -> list[Observation]:
    """1/3秒ごとのコマを段階的に推論し、すべてのコマを調べたときと同じ形の観測を返す。

    まず COARSE_STEP コマおき（1秒ごと）に推論し、found（トレー付近の犬）が当てはまったコマの
    前後 COARSE_STEP 未満のコマも推論する。当てはまればさらに前後へ広げるので、当てはまるコマを
    間が COARSE_STEP 未満のものでつないだ塊は、1コマでも粗い間隔のコマを含めば丸ごと調べる。
    推論しなかったコマは犬なしとする。found が summarize の使う枠をすべて含むなら、
    どの塊も粗い間隔のコマを含むとき、指標はすべてのコマを調べたときと同じになる。
    手前へ広げるときは直前の COARSE_STEP - 1 コマだけを手元に持ち、それより前は読み直して調べる。
    """
    results: dict[int, Sequence[ScoredBox]] = {}
    stamps: list[float] = []
    aligned: list[bool] = []
    # 推論したか、位置合わせに失敗して推論できないと分かったコマ。
    visited: set[int] = set()
    wanted: set[int] = set()
    first = True
    while first or wanted:
        targets, wanted = wanted, set()
        last = max(targets, default=-1)
        # 直近の、まだ推論していないコマ。手前へ広げるときに読み直さずに使う。
        recent: dict[int, Frame] = {}
        until = -1  # 犬が見つかったコマの後ろ側を、このコマまで調べる
        with closing(frames()) as source:
            for index, (stamp, frame) in enumerate(source):
                if first:
                    stamps.append(stamp)
                    aligned.append(frame is not None)
                elif index > last and index > until:
                    break
                for old in [key for key in recent if key <= index - COARSE_STEP]:
                    del recent[old]
                if index in visited:
                    continue
                due = index in targets or index <= until or (first and index % COARSE_STEP == 0)
                if not due:
                    if frame is not None:
                        recent[index] = frame
                    continue
                queue: list[tuple[int, Frame | None]] = [(index, frame)]
                queued = {index}
                while queue:
                    position, image = queue.pop()
                    visited.add(position)
                    # 位置合わせに失敗したコマは犬がトレーを隠したのかもしれないので、
                    # 犬が見つかったコマと同じく前後を調べる手がかりにする。
                    if image is not None:
                        results[position] = predict(image)
                        if not found(results[position], image.shape):
                            continue
                    until = max(until, position + COARSE_STEP - 1)
                    for before in range(max(0, position - COARSE_STEP + 1), position):
                        if before in visited or before in queued:
                            continue
                        if not aligned[before] or before in recent:
                            queue.append((before, recent.pop(before, None)))
                            queued.add(before)
                        else:
                            wanted.add(before)
        first = False
    return [
        (stamp, results.get(index, []) if aligned[index] else None)
        for index, stamp in enumerate(stamps)
    ]


def screen_clip(
    path: str | Path,
    predict: ScoredPredict,
    roi: AnyROI,
    confidence: float,
    *,
    tray_tracker: TrayTracker | None = None,
) -> Screening:
    """動画を1/3秒ごとに調べて指標を求める。predict は WEAK_CONFIDENCE 以上の枠を返すこと。"""
    return measure_clip(path, predict, roi, confidence, tray_tracker=tray_tracker)[0]


def measure_clip(
    path: str | Path,
    predict: ScoredPredict,
    roi: AnyROI,
    confidence: float,
    *,
    tray_tracker: TrayTracker | None = None,
) -> tuple[Screening, ScreeningCost]:
    """screen_clip と同じ指標と、それを求めた所要時間と推論の回数を返す。

    位置合わせはすべてのコマで行い、推論は staged_observations の段階的な調べ方で絞る。
    所要時間と内訳は debug ログにも出す。
    """
    spent = {"取り出し": 0.0, "位置合わせ": 0.0, "推論": 0.0}
    passes = predicted = 0
    # 位置合わせに失敗したコマには枠がないので、形は位置合わせできたコマのものを使う。
    shape: Shape = (1, 1, 3)

    def frames() -> Generator[tuple[float, Frame | None], None, None]:
        nonlocal passes, shape
        passes += 1
        with closing(sampled_frames(path)) as source:
            while True:
                started = time.perf_counter()
                item = next(source, None)
                decoded = time.perf_counter()
                spent["取り出し"] += decoded - started
                if item is None:
                    return
                stamp, frame = item
                if tray_tracker is not None and frame is not None:
                    frame = tray_tracker.align(frame)
                    spent["位置合わせ"] += time.perf_counter() - decoded
                if frame is not None:
                    shape = frame.shape
                yield stamp, frame

    def timed(frame: Frame) -> list[ScoredBox]:
        nonlocal predicted
        predicted += 1
        started = time.perf_counter()
        try:
            return predict(frame)
        finally:
            spent["推論"] += time.perf_counter() - started

    started = time.perf_counter()
    observations = staged_observations(
        frames, timed, lambda boxes, frame_shape: near_tray(boxes, roi, frame_shape)
    )
    summarized = time.perf_counter()
    result = summarize(observations, roi, shape, confidence)
    finished = time.perf_counter()
    logger.debug(
        "ふるい分け %.1f秒（コマ %d、推論 %d回、読み込み %d回／"
        "取り出し %.2f秒、位置合わせ %.2f秒、推論 %.2f秒、集計 %.2f秒）",
        finished - started,
        result.sampled,
        predicted,
        passes,
        spent["取り出し"],
        spent["位置合わせ"],
        spent["推論"],
        finished - summarized,
    )
    return result, ScreeningCost(finished - started, predicted)


class ClipScreener:
    """動画の指標を求めて記録する。判定の前に呼ぶが、判定の流れは変えない。

    OpenCV のネットはスレッド間で共有しないので、検出器は最初に呼ばれたスレッドで作る。
    scene は動画の行から、録画時の監視範囲とトレー追従を返す。
    """

    def __init__(
        self,
        store: "ScreeningStore",
        scene: Callable[["ClipRow"], tuple[AnyROI, TrayTracker | None]],
        model_dir: Path,
        confidence: float,
    ) -> None:
        self.store, self.scene = store, scene
        self.model_dir, self.confidence = model_dir, confidence
        self.predict: ScoredPredict | None = None

    def __call__(self, path: Path, row: "ClipRow", *, again: bool = False) -> Screening | None:
        """指標を求めて保存する。いまの版で記録済みなら、again のときだけ求め直す。"""
        saved = self.store.get(row["id"])
        if saved is not None and saved["version"] == SCREENING_VERSION and not again:
            return None
        if self.predict is None:
            from ..features import dog

            self.predict = dog.DogDetector(self.model_dir, WEAK_CONFIDENCE).predict_scored
        roi, tracker = self.scene(row)
        result, cost = measure_clip(path, self.predict, roi, self.confidence, tray_tracker=tracker)
        if not self.store.save(row["id"], result, cost=cost):
            raise OSError("動画の状態が変わりました")
        return result
