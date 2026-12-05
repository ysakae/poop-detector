"""FFmpeg が出す断片化 MP4 を、先頭（初期化）とコマごとの断片に分ける。"""

import struct
from collections.abc import Iterator
from dataclasses import dataclass

HEADER = struct.Struct(">I4s")
# 断片のサンプルの印のうち「同期サンプル（キーフレーム）ではない」を表すビット（ISO/IEC 14496-12）。
NON_SYNC = 0x00010000
# 1つの箱の上限。カメラの1コマ（1080p で数百KB まで）を十分に超え、壊れた長さで溜め込まない。
MAX_BOX_BYTES = 16 * 1024 * 1024


class UnsupportedStreamError(ValueError):
    """H.264 の断片化 MP4 ではない（ブラウザーへ中継できない）。"""


@dataclass(frozen=True)
class Init:
    """ftyp と moov。ブラウザーの SourceBuffer に最初に渡す。codec は RFC 6381 の形。"""

    data: bytes
    codec: str


@dataclass(frozen=True)
class Fragment:
    """moof と mdat の組（このツールの FFmpeg の設定では1コマ）。"""

    data: bytes
    keyframe: bool


def _children(payload: bytes) -> Iterator[tuple[bytes, bytes]]:
    offset = 0
    while offset + HEADER.size <= len(payload):
        size, kind = HEADER.unpack_from(payload, offset)
        if size < HEADER.size or offset + size > len(payload):
            return
        yield kind, payload[offset + HEADER.size : offset + size]
        offset += size


def codec_of(moov: bytes) -> str:
    """moov の avcC から、ブラウザーに伝えるコーデックの名前（avc1.PPCCLL）を求める。"""
    start = moov.find(b"avcC")
    config = moov[start + 4 : start + 8] if start >= 0 else b""
    if len(config) < 4 or config[0] != 1:
        raise UnsupportedStreamError("H.264 の映像ではありません")
    return "avc1.{:02X}{:02X}{:02X}".format(*config[1:4])


def is_keyframe(moof: bytes) -> bool:
    """moof の最初のサンプルがキーフレームか。印がなければキーフレームとみなさない。"""
    for kind, traf in _children(moof[HEADER.size :]):
        if kind != b"traf":
            continue
        default = None
        for child, body in _children(traf):
            if len(body) < 4:
                continue
            flags = int.from_bytes(body[1:4], "big")
            if child == b"tfhd":
                offset = 8 + 8 * bool(flags & 0x01) + 4 * bool(flags & 0x02)
                offset += 4 * bool(flags & 0x08) + 4 * bool(flags & 0x10)
                if flags & 0x20 and len(body) >= offset + 4:
                    default = struct.unpack_from(">I", body, offset)[0]
            elif child == b"trun":
                offset = 8 + 4 * bool(flags & 0x01)
                if flags & 0x04 and len(body) >= offset + 4:
                    return not struct.unpack_from(">I", body, offset)[0] & NON_SYNC
                if flags & 0x400 and len(body) >= offset + 4:
                    # サンプルごとの印。最初のサンプルの印は、長さ・大きさの欄の後ろにある。
                    offset += 4 * bool(flags & 0x100) + 4 * bool(flags & 0x200)
                    if len(body) >= offset + 4:
                        return not struct.unpack_from(">I", body, offset)[0] & NON_SYNC
                if default is not None:
                    return not default & NON_SYNC
    return False


class Splitter:
    """パイプから少しずつ届くバイト列を、Init と Fragment に分ける。"""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._head = bytearray()  # moov までの箱（ftyp など）
        self._moof: bytes | None = None
        self._ready = False

    def feed(self, data: bytes) -> Iterator[Init | Fragment]:
        self._buffer += data
        while len(self._buffer) >= HEADER.size:
            size, kind = HEADER.unpack_from(self._buffer)
            if size < HEADER.size or size > MAX_BOX_BYTES:
                # 64ビットの長さ（size=1）や末尾までの箱（size=0）は、FFmpeg のこの出力では使わない。
                raise UnsupportedStreamError("断片化 MP4 の箱の長さが不正です")
            if len(self._buffer) < size:
                return
            box = bytes(self._buffer[:size])
            del self._buffer[:size]
            yield from self._box(kind, box)

    def _box(self, kind: bytes, box: bytes) -> Iterator[Init | Fragment]:
        if not self._ready:
            if kind in (b"moof", b"mdat"):
                raise UnsupportedStreamError("断片化 MP4 の先頭（moov）がありません")
            self._head += box
            if kind == b"moov":
                self._ready = True
                yield Init(bytes(self._head), codec_of(box))
            return
        if kind == b"moof":
            self._moof = box
        elif kind == b"mdat" and self._moof is not None:
            moof, self._moof = self._moof, None
            yield Fragment(moof + box, is_keyframe(moof))
