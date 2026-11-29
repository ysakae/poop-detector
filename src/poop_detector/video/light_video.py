"""外の回線で見るための軽い版の動画（縮めて圧縮を強めた MP4）。

動画と同じ clips/ に `<ID>.light.mp4` で置く。録画の容量には数えるが、元の動画から作り直せるので
バックアップには入れない。録画を整理するときは clip_storage が一緒に消す。

実際の録画（1280×720・5fps・約500kbps）では、360p・CRF 28 で約1/13の大きさになった
（60秒で約4MBが約0.3MB）。キーフレームの間隔は既定（250コマ）のままにする。間隔を詰めると
シークは速くなるが、静止した場面が多いのでキーフレームが大きさの大半を占め、2〜3倍に増える。
軽い版は丸ごと読んでも小さいので、間隔を詰めないほうが速い。
"""

import logging
import os
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .clips import ClipRow, ClipStore

SUFFIX = ".light.mp4"
HEIGHT = 360  # 軽い版の高さ（ピクセル）。これより小さい動画は広げない。
CRF = 28
TIMEOUT = 60  # 変換を打ち切る秒数（4分の録画でも数秒で終わる）
logger = logging.getLogger(__name__)
# GUI では同じ動画への要求（iPhone の Safari が送る複数の Range 要求）が重なるので、
# プロセスの中では1本ずつ作る。監視と GUI が同時に作っても、一時ファイルを置き換えるだけで壊れない。
_lock = threading.Lock()


def light_path(video: Path) -> Path:
    """動画のファイルに対応する軽い版の場所。"""
    return video.with_name(video.stem + SUFFIX)


def create_light(video: Path) -> Path:
    """FFmpeg で軽い版を作る。失敗したら OSError か subprocess のエラーを送出する。"""
    executable = shutil.which("ffmpeg")
    if not executable:
        raise OSError("FFmpegが見つかりません")
    target = light_path(video)
    temporary = target.with_name(f"{video.stem}.light.{os.getpid()}.part.mp4")
    command = [
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video),
        "-an",
        "-vf",
        f"scale=-2:'min({HEIGHT},ih)'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        str(CRF),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(temporary),
    ]
    try:
        # shutil.which で見つけた FFmpeg を、固定の引数と clips/ の中のパスだけで起動する。
        subprocess.run(  # noqa: S603
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT,
            check=True,
        )
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def ensure_light(store: "ClipStore", row: "ClipRow | sqlite3.Row | None") -> Path | None:
    """変換済みの動画の軽い版。まだなければ作る。作れないときは None（元の動画を使う）。"""
    # video_path は、clips/ の外を指す行やファイルのない行を None にする。
    video = store.video_path(row)
    if video is None:
        return None
    target = light_path(video)
    with _lock:
        if target.is_file() and not target.is_symlink():
            return target
        try:
            return create_light(video)
        except (OSError, subprocess.SubprocessError):
            logger.warning("動画の軽い版を作れませんでした")
            return None
