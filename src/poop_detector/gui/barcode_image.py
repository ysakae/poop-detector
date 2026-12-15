"""写真からバーコード（JAN）の番号を読み取る。写真は保存しない。

iPhone の Safari にはブラウザーのバーコード読み取り（BarcodeDetector）がないので、
端末によらず使えるよう、サーバーの OpenCV で読む。
"""

import cv2
import numpy as np

from ..errors import InvalidInputError
from ..frames import Frame
from ..records.barcodes import parse_barcode

PHOTO_ERROR = "写真を読み取れませんでした。もう一度撮ってください"
# 画面の barcode.js は長い辺を 2000 ピクセルに縮めて送る。
MAX_SIDE = 4096
# OpenCV の読み取りは線の太さと傾きで取りこぼすので、大きさと角度を変えて試す。
SIDES = (1600, 1000, 1300, 700, 500, 2000)
ANGLES = (0, 10, -10, 45)


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """復号せずに、JPEG の見出しから幅と高さを読む。JPEG でなければ None。"""
    if not data.startswith(b"\xff\xd8"):
        return None
    at = 2
    while at + 9 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[at + 5 : at + 7], "big")
            return int.from_bytes(data[at + 7 : at + 9], "big"), height
        at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return None


def _decode(data: bytes) -> Frame:
    size = _jpeg_size(data)
    if size is None or not 0 < min(size) <= max(size) <= MAX_SIDE:
        raise InvalidInputError(PHOTO_ERROR)
    try:
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    except cv2.error:
        image = None
    if image is None:
        raise InvalidInputError(PHOTO_ERROR)
    return image


def _transform(image: Frame, side: int, angle: int) -> Frame:
    """長い辺を side にし、angle 度だけ傾ける（はみ出さない大きさの白い背景に置く）。"""
    height, width = image.shape[:2]
    scale = side / max(height, width)
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        height, width = image.shape[:2]
    if not angle:
        return image
    canvas = int(np.hypot(height, width)) + 1
    turn = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
    turn[:, 2] += [(canvas - width) / 2, (canvas - height) / 2]
    return cv2.warpAffine(image, turn, (canvas, canvas), borderValue=(255,))


def _valid(text: str) -> str:
    try:
        return parse_barcode(text)
    except InvalidInputError:
        return ""


def read_barcode(data: bytes) -> str | None:
    """JPEG の写真から番号を読む。バーコードが見つからなければ None。

    小さくぼけた写真では、検査用の数字まで合う別の番号に誤読することがある。
    大きさか角度を変えて2回同じ番号が読めたときだけ採用する。
    """
    image = _decode(data)
    largest = max(image.shape[:2])
    # 写真より大きな辺は、どれも元の大きさのままの同じ画像になるので1回だけ試す。
    sides = dict.fromkeys(min(side, largest) for side in SIDES)
    detector = cv2.barcode.BarcodeDetector()
    seen: set[str] = set()
    for angle in ANGLES:
        for side in sides:
            _, codes, _, _ = detector.detectAndDecodeWithType(_transform(image, side, angle))
            found = {code for text in codes if (code := _valid(text))}
            if agreed := seen & found:
                return min(agreed)
            seen |= found
    return None
