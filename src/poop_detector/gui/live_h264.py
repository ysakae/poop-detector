"""カメラの H.264 を、断片化 MP4 のまま認証済みブラウザーへ流す（MSE で再生する）。"""

import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from ..capture.h264_relay import STALL_SECONDS, START_SECONDS, H264Relay, Ready

if TYPE_CHECKING:
    from .server import GuiApp

SESSION_CHECK_INTERVAL = 3.0  # 流している間も、ログアウトや無効にしたユーザーを確かめ直す間隔
WAIT_SECONDS = 1.0  # 新しい断片を待つ1回の長さ（この間隔でセッションと停止を確かめる）


def session_active(gui: "GuiApp", session_id: str) -> bool:
    session = gui.sessions.lookup(session_id)
    user = gui.accounts.users.get(session.user_id) if session and session.user_id else None
    return user is not None and user.active


async def h264_chunks(
    gui: "GuiApp", relay: H264Relay, ready: Ready, session_id: str
) -> AsyncIterator[bytes]:
    """先頭、最後のキーフレームからの断片、その後の断片を順に送る。止まったら終える。"""
    try:
        yield ready.data
        seq = None
        last_data = next_check = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= next_check:
                if not await run_in_threadpool(session_active, gui, session_id):
                    break
                next_check = now + SESSION_CHECK_INTERVAL
            result = await run_in_threadpool(
                relay.chunks_after, ready.generation, seq, WAIT_SECONDS
            )
            if result is None:
                break  # FFmpeg が止まった（カメラの切断など）。ブラウザーがつなぎ直す。
            _, seq, chunks = result
            if chunks:
                last_data = now
                yield b"".join(chunks)
            elif now - last_data >= STALL_SECONDS:
                break
    finally:
        relay.release()


async def live_h264(request: Request) -> Response:
    session_id = getattr(request.state, "session_id", None)
    if not session_id or request.headers.get("Sec-Fetch-Site") == "cross-site":
        return Response("アクセスできません", status_code=403)
    if request.method != "GET":
        return Response(status_code=405, headers={"Allow": "GET"})
    gui: GuiApp = request.app.state.gui
    relay = gui.h264
    if relay is None:
        return Response("見つかりません", status_code=404)
    await run_in_threadpool(relay.acquire)
    ready = await run_in_threadpool(relay.wait_init, START_SECONDS)
    if ready is None:
        relay.release()
        # ブラウザーはこの応答で、JPEG を1枚ずつ取りに行く方式に戻る。
        return Response("カメラの H.264 を受け取れません", status_code=503)
    return StreamingResponse(
        h264_chunks(gui, relay, ready, session_id),
        media_type="video/mp4",
        headers={"X-Live-Codec": ready.codec, "X-Accel-Buffering": "no"},
    )
