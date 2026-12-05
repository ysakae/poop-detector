"""見ている人がいる間だけ、カメラの H.264 を再エンコードせずに断片化 MP4 で中継する。"""

import logging
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import fmp4

logger = logging.getLogger(__name__)
IDLE_SECONDS = (
    10.0  # 最後の人が閉じてから FFmpeg を止めるまで（ページの再読み込みでつなぎ直さない）
)
START_SECONDS = 10.0  # 起動してから先頭が届くまで待つ時間（RTSP の接続と映像の情報の読み取り）
STALL_SECONDS = (
    5.0  # 映像がこれだけ届かなければ FFmpeg を止める（ブラウザーはつなぎ直すか JPEG に戻る）
)
RETRY_SECONDS = 60.0  # 起動に失敗したら、この間は試さない（カメラへ何度もつなぎにいかない）
# 遅れている人に溜まった断片がこれを超えたら、最後のキーフレームまで飛ばす（15fps で約3秒）。
MAX_LAG_FRAGMENTS = 45
READ_BYTES = 64 * 1024


def ffmpeg_command(source: str) -> list[str]:
    """RTSP の映像をそのまま（-c:v copy）、1コマごとの断片化 MP4 にして標準出力へ出す。"""
    executable = shutil.which("ffmpeg")
    if not executable:
        raise OSError("FFmpegが見つかりません")
    return [
        executable,
        "-hide_banner",
        "-loglevel",
        "quiet",
        "-rtsp_transport",
        "tcp",
        "-i",
        source,
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        "copy",
        # パイプの書き込みを溜めず、1コマごとに渡す（既定では32KB 溜まるまで待つ）。
        "-flush_packets",
        "1",
        "-f",
        "mp4",
        "-movflags",
        "frag_every_frame+empty_moov+default_base_moof",
        "pipe:1",
    ]


@dataclass(frozen=True)
class Ready:
    """中継の先頭（初期化）。generation は FFmpeg を起動するたびに変わる。"""

    data: bytes
    codec: str
    generation: int


class H264Relay:
    """FFmpeg を1つだけ動かし、何人で見ても同じ断片を配る。"""

    def __init__(
        self,
        source: Callable[[], str],
        *,
        spawn: Callable[..., Any] = subprocess.Popen,
        command: Callable[[str], list[str]] = ffmpeg_command,
        idle_seconds: float = IDLE_SECONDS,
        stall_seconds: float = STALL_SECONDS,
        start_seconds: float = START_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
    ) -> None:
        self.source, self.spawn, self.command = source, spawn, command
        self.idle_seconds, self.stall_seconds = idle_seconds, stall_seconds
        self.start_seconds, self.retry_seconds = start_seconds, retry_seconds
        self._lock = threading.Condition()
        self._viewers = 0
        self._generation = 0
        self._process: Any = None
        self._init: fmp4.Init | None = None
        # 前のキーフレームからの断片 (番号, 中身, キーフレームか)。
        self._fragments: deque[tuple[int, bytes, bool]] = deque()
        self._seq = 0
        self._last_data = 0.0
        self._idle_since: float | None = None
        self._failed_at = float("-inf")
        self._closed = False

    # --- 見る人の出入り ---

    def acquire(self) -> None:
        """見る人が1人増えた。動いていなければ FFmpeg を起動する。"""
        with self._lock:
            self._viewers += 1
            self._idle_since = None
            if self._process is None and not self._closed:
                self._start()

    def release(self) -> None:
        with self._lock:
            self._viewers = max(0, self._viewers - 1)
            if self._viewers == 0:
                self._idle_since = time.monotonic()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop()

    def wait_init(self, timeout: float) -> Ready | None:
        """先頭が届くまで待つ。起動できない・カメラにつながらなければ None。"""
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._init is None:
                remaining = deadline - time.monotonic()
                if self._process is None or remaining <= 0:
                    return None
                self._lock.wait(remaining)
            return Ready(self._init.data, self._init.codec, self._generation)

    def chunks_after(
        self, generation: int, seq: int | None, timeout: float
    ) -> tuple[int, int, list[bytes]] | None:
        """seq より後の断片を (世代, 最後の番号, 断片) で返す。世代が変わった（止まった）なら None。

        seq が None（見始め）か、遅れが MAX_LAG_FRAGMENTS を超えたときは、最後のキーフレームから渡す。
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                if self._generation != generation or self._process is None:
                    return None
                pending = [item for item in self._fragments if seq is None or item[0] > seq]
                lagging = seq is not None and (
                    len(pending) > MAX_LAG_FRAGMENTS
                    or (self._fragments and self._fragments[0][0] > seq + 1)
                )
                if seq is None or lagging:
                    keys = [index for index, item in enumerate(pending) if item[2]]
                    pending = pending[keys[-1] :] if keys else []
                if pending:
                    return generation, pending[-1][0], [item[1] for item in pending]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return generation, seq if seq is not None else -1, []
                self._lock.wait(remaining)

    # --- FFmpeg ---

    def _start(self) -> None:
        now = time.monotonic()
        if now - self._failed_at < self.retry_seconds:
            return
        source = self.source().strip()
        if not source:
            self._failed_at = now
            return
        try:
            # 固定の引数とカメラの URL だけで起動する。URL を含むので、コマンドもエラー出力も出さない。
            process = self.spawn(
                self.command(source),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            logger.warning("ライブ映像の中継（FFmpeg）を起動できません")
            self._failed_at = now
            return
        self._generation += 1
        self._process = process
        self._init = None
        self._fragments.clear()
        self._last_data = now
        generation = self._generation
        threading.Thread(
            target=self._read, args=(process, generation), name="h264-relay", daemon=True
        ).start()
        threading.Thread(
            target=self._watch, args=(generation,), name="h264-watch", daemon=True
        ).start()

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            self._generation += 1
            self._init = None
            self._fragments.clear()
            if process.poll() is None:
                process.kill()
        self._lock.notify_all()

    def _read(self, process: Any, generation: int) -> None:
        splitter = fmp4.Splitter()
        started = False
        try:
            while chunk := process.stdout.read1(READ_BYTES):
                parts = list(splitter.feed(chunk))
                with self._lock:
                    if self._generation != generation:
                        return
                    self._last_data = time.monotonic()
                    for part in parts:
                        started = True
                        self._add(part)
                    self._lock.notify_all()
        except (OSError, ValueError):
            logger.warning("ライブ映像の中継を読めません")
        finally:
            with self._lock:
                if self._generation == generation:
                    if not started:
                        self._failed_at = time.monotonic()
                        logger.warning("カメラから H.264 の映像を受け取れません")
                    self._stop()
            process.wait(timeout=5)

    def _add(self, part: fmp4.Init | fmp4.Fragment) -> None:
        if isinstance(part, fmp4.Init):
            self._init = part
            return
        self._seq += 1
        if part.keyframe:
            # 前のキーフレームから後ろだけを残す（遅れている人がそこから続けられる）。
            keys = [index for index, item in enumerate(self._fragments) if item[2]]
            if keys:
                for _ in range(keys[-1]):
                    self._fragments.popleft()
        elif not self._fragments:
            return  # キーフレームの前の断片は、だれにも渡せない
        self._fragments.append((self._seq, part.data, part.keyframe))

    def _watch(self, generation: int) -> None:
        """見る人がいなくなったときと、映像が止まったときに FFmpeg を止める。"""
        while True:
            with self._lock:
                if self._generation != generation:
                    return
                now = time.monotonic()
                idle = self._idle_since is not None and now - self._idle_since >= self.idle_seconds
                limit = self.stall_seconds if self._init is not None else self.start_seconds
                stalled = now - self._last_data >= limit
                if idle or stalled:
                    if stalled and self._init is None:
                        self._failed_at = now
                        logger.warning("カメラから H.264 の映像を受け取れません")
                    elif stalled:
                        logger.info("カメラの H.264 が届かないので、中継を止めます")
                    self._stop()
                    return
                self._lock.wait(min(self.idle_seconds, self.stall_seconds) / 4)
