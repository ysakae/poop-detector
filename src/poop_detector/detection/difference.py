"""画像差分は排泄物の識別ではなく変化の候補を返す。"""

from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

import cv2
import numpy as np
from numpy.typing import NDArray

from ..errors import ReferenceMismatchError
from ..frames import Frame, Mask, Shape

# empty: 基準と同じ、candidate: 小さな変化の候補、occupied: 遮蔽、unstable: 広範囲の変動
ObservationKind: TypeAlias = Literal["empty", "candidate", "occupied", "unstable"]


@dataclass
class Observation:
    """1フレームの判定結果。kind は empty・candidate・occupied・unstable のいずれか。"""

    kind: ObservationKind
    score: float


@dataclass(frozen=True)
class Planes:
    """差分に使う、ぼかした明るさと色（a・b）の画像。1フレームにつき一度だけ求めて使い回す。

    shape は元の画像の形で、基準との解像度の照合に使う。
    """

    shape: Shape
    gray: Frame
    color: Frame


class Detector:
    """空のトイレの基準画像との明るさ・色の差分から、変化の候補を判定する。"""

    def __init__(
        self,
        baseline: Frame | Planes,
        threshold: int = 30,
        min_area: int = 40,
        occupied_ratio: float = 0.18,
        color_threshold: int = 20,
    ) -> None:
        """baseline に求め済みの Planes を渡せば、基準の画像の変換を省く。"""
        planes = baseline if isinstance(baseline, Planes) else self.planes(baseline)
        self.shape = planes.shape
        self.baseline = planes.gray
        self.threshold = threshold
        self.min_area = min_area
        self.occupied_ratio = occupied_ratio
        self.color_threshold = color_threshold
        self.baseline_color = planes.color

    @staticmethod
    def color(frame: Frame) -> Frame:
        """Lab の a・b の2チャンネルを、メモリー上で連続した配列で返す。

        連続していないビューを cv2.absdiff などに渡すと、OpenCV が遅い経路で処理し、
        1フレームの判定が百倍以上遅くなる。ぼかしはチャンネルごとなので、先に取り出しても
        結果は同じ。
        """
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        # np.ascontiguousarray より np.stack のほうが数倍速い。
        planes = np.stack([lab[:, :, 1], lab[:, :, 2]], axis=2)
        blurred: Frame = cv2.GaussianBlur(planes, (5, 5), 0)
        return blurred

    @staticmethod
    def channel_max(planes: Frame) -> Frame:
        """a・b の差の大きいほう。np.max(axis=2) は長さ2の軸の集約が遅いので使わない。"""
        result: Frame = np.maximum(planes[:, :, 0], planes[:, :, 1])
        return result

    @staticmethod
    def gray(frame: Frame) -> Frame:
        return cv2.GaussianBlur(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (5, 5), 0)

    @classmethod
    def planes(cls, frame: Frame) -> Planes:
        return Planes(frame.shape, cls.gray(frame), cls.color(frame))

    def valid_region(self, frame: Frame, valid_mask: Mask | None = None) -> NDArray[np.bool_]:
        if frame.shape != self.shape:
            raise ReferenceMismatchError(
                "基準画像と解像度が異なります。基準画像を再登録してください"
            )
        if valid_mask is None:
            valid = np.ones(frame.shape[:2], dtype=bool)
        else:
            valid = np.asarray(valid_mask) > 0
            if valid.shape != frame.shape[:2] or not np.any(valid):
                raise ValueError("監視マスクの形状または面積が不正です")
        return valid

    def difference_mask(
        self, frame: Frame, valid: NDArray[np.bool_], planes: Planes | None = None
    ) -> Frame:
        """基準と違う画素を 255 にした画像。planes を渡せば frame の変換を省く。"""
        planes = planes or self.planes(frame)
        diff = cv2.absdiff(planes.gray, self.baseline)
        mask = cv2.threshold(diff, self.threshold, 255, cv2.THRESH_BINARY)[1]
        if self.color_threshold:
            color_diff = cv2.absdiff(planes.color, self.baseline_color)
            mask[self.channel_max(color_diff) > self.color_threshold] = 255
        mask[~valid] = 0
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        mask[~valid] = 0
        return mask

    def analyze(self, frame: Frame, valid_mask: Mask | None = None) -> Observation:
        valid = self.valid_region(frame, valid_mask)
        gray = self.gray(frame)
        signed = gray.astype(np.int16) - self.baseline.astype(np.int16)
        if float(np.mean(np.abs(signed[valid]) > self.threshold)) > 0.8:
            return Observation("unstable", 0.0)
        return self.classify_mask(self.difference_mask(frame, valid), valid)

    def classify_mask(self, mask: Frame, valid: NDArray[np.bool_]) -> Observation:
        ratio = float(np.count_nonzero(mask)) / np.count_nonzero(valid)
        if ratio >= self.occupied_ratio:
            return Observation("occupied", ratio)
        contours = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
        candidates: list[float] = []
        height, width = mask.shape
        margin = max(1, round(min(height, width) * 0.01))
        # 斜辺やくぼみも含めた監視領域の境界からの距離を使う。
        padded = np.pad(valid.astype(np.uint8), 1)
        distance = cv2.distanceTransform(padded, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)[1:-1, 1:-1]
        boundary = valid & (distance <= margin + 1)
        for contour in contours:
            area = cv2.contourArea(contour)
            _, _, w, h = cv2.boundingRect(contour)
            # ROI外から入り込んだ体の一部は、面積が小さくても遮蔽として保留する。
            # 輪郭の座標は整数だが、OpenCV の型スタブは小数も含めるので、dtype を絞らずに受ける。
            coords: NDArray[Any] = contour[:, 0, :]
            if area >= self.min_area and np.any(boundary[coords[:, 1], coords[:, 0]]):
                return Observation("occupied", ratio)
            if area >= self.min_area and min(w, h) / max(w, h) >= 0.1:
                candidates.append(area)
        return Observation("candidate" if candidates else "empty", ratio)


class IncrementalDetector(Detector):
    """空の基準と通知済み状態の両方を使い、追加された変化だけを評価する。"""

    def __init__(
        self,
        baseline: Frame,
        threshold: int = 30,
        min_area: int = 40,
        occupied_ratio: float = 0.18,
        color_threshold: int = 20,
    ) -> None:
        super().__init__(baseline, threshold, min_area, occupied_ratio, color_threshold)
        self.accept(baseline)

    def accept(self, frame: Frame) -> None:
        """通知済みの状態として frame を覚え、以降はこの状態からの追加分だけを評価する。"""
        self.valid_region(frame)
        self.reference_image = frame.copy()
        # 通知済み状態は次に accept するまで変わらないので、変換と強さは一度だけ求める。
        self.reference_planes = self.planes(self.reference_image)
        self.reference = Detector(
            self.reference_planes,
            self.threshold,
            self.min_area,
            self.occupied_ratio,
            self.color_threshold,
        )
        self.reference_strength = self.strength(frame, self.reference_planes)

    def wear_ratio(self, valid_mask: Mask | None = None) -> float:
        """通知済み状態が空の基準と違う画素の割合（シートの汚れの積み重なりの目安）。"""
        valid = self.valid_region(self.reference_image, valid_mask)
        mask = self.difference_mask(self.reference_image, valid)
        return float(np.count_nonzero(mask)) / np.count_nonzero(valid)

    def strength(self, frame: Frame, planes: Planes | None = None) -> NDArray[np.floating[Any]]:
        planes = planes or self.planes(frame)
        gray: NDArray[np.floating[Any]] = (
            cv2.absdiff(planes.gray, self.baseline).astype(np.float32) / self.threshold
        )
        if not self.color_threshold:
            return gray
        color = self.channel_max(cv2.absdiff(planes.color, self.baseline_color))
        combined: NDArray[np.floating[Any]] = np.maximum(
            gray, color.astype(np.float32) / self.color_threshold
        )
        return combined

    def analyze(
        self, frame: Frame, valid_mask: Mask | None = None, planes: Planes | None = None
    ) -> Observation:
        """planes を渡せば frame の変換を省く（監視ループは同じ変換を動きの確認にも使う）。"""
        valid = self.valid_region(frame, valid_mask)
        planes = planes or self.planes(frame)
        dirty = self.difference_mask(frame, valid, planes)
        if not np.any(dirty):
            return Observation("empty", 0.0)
        mask = self.addition_mask(frame, valid, dirty, planes)
        result = self.classify_mask(mask, valid)
        if result.score > 0.8:
            return Observation("unstable", result.score)
        return result

    def addition_mask(
        self,
        frame: Frame,
        valid: NDArray[np.bool_],
        dirty: Frame | None = None,
        planes: Planes | None = None,
    ) -> Frame:
        planes = planes or self.planes(frame)
        if dirty is None:
            dirty = self.difference_mask(frame, valid, planes)
        delta = self.reference.difference_mask(frame, valid, planes)
        # 基準へ近づく変化（拭き取り・乾燥など）を追加物体として扱わない。
        additions = (
            (delta > 0)
            & (dirty > 0)
            & (self.strength(frame, planes) >= self.reference_strength - 0.05)
        )
        return cv2.morphologyEx(
            additions.astype(np.uint8) * 255, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)
        )

    def changed_from(
        self,
        frame: Frame,
        previous: Frame | Planes,
        valid_mask: Mask | None = None,
        planes: Planes | None = None,
    ) -> bool:
        """previous から min_area 以上の画素が変わったか。

        previous と planes に求め済みの Planes を渡せば、どちらの画像も変換し直さない。
        """
        detector = Detector(
            previous, self.threshold, self.min_area, self.occupied_ratio, self.color_threshold
        )
        valid = self.valid_region(frame, valid_mask)
        mask = detector.difference_mask(frame, valid, planes)
        return bool(np.count_nonzero(mask) >= self.min_area)
