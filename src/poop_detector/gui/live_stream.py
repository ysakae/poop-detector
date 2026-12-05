"""監視の最新JPEGを、ブラウザーが1枚ずつ取りに来る形で配信する。

ブラウザーは1枚を受け取って表示してから、次の1枚を要求する（static/live.js）。返すのは
いつもその時点の最新のコマなので、回線が細ければコマ数が減るだけで、遅れはたまらない。

以前は1本の接続に新しいコマを流し続けていた（MJPEG）。外の細い回線では、送りきれないコマが
途中（Tailscale Serve などのプロキシや端末）にたまって映像が1秒に0.5秒ずつ遅れていき、
送信が詰まった配信をサーバーが閉じるたびに映像が消えていた。
"""

import asyncio
import time
from typing import TYPE_CHECKING

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from ..capture.live_preview import FRAME_INTERVAL

if TYPE_CHECKING:
    from ..capture.live_preview import LivePreview
    from .server import GuiApp

# 新しいコマがなければ、この秒数まで待ってから 204 を返す（受け取ったコマの次を待つ長さ）。
NEXT_WAIT = 2.0


async def next_frame(
    preview: "LivePreview", after: str | None, wait: float
) -> tuple[bytes, str] | None:
    """after より新しいコマを待って返す。wait 秒のうちにできなければ None。"""
    await run_in_threadpool(preview.request_frame)
    deadline = time.monotonic() + wait
    while True:
        frame = await run_in_threadpool(preview.latest, after)
        if frame is not None or time.monotonic() >= deadline:
            return frame
        await asyncio.sleep(FRAME_INTERVAL / 2)


async def live_next(request: Request) -> Response:
    """`?after=` で受け取ったコマの時刻を渡すと、それより新しいコマを返す。

    200 は JPEG（X-Frame-Time に撮影時刻）、204 はまだ新しいコマがない、503 は監視の映像がない。
    """
    session_id = getattr(request.state, "session_id", None)
    if not session_id or request.headers.get("Sec-Fetch-Site") == "cross-site":
        return Response("アクセスできません", status_code=403)
    if request.method != "GET":
        return Response(status_code=405, headers={"Allow": "GET"})
    gui: GuiApp = request.app.state.gui
    preview = gui.preview
    frame = await next_frame(preview, request.query_params.get("after") or None, NEXT_WAIT)
    if frame is None:
        if await run_in_threadpool(preview.frame_time) is None:
            return Response("現在の映像を取得できません", status_code=503)
        return Response(status_code=204)
    jpeg, stamp = frame
    headers = {"X-Frame-Time": stamp}
    tray_state = await run_in_threadpool(preview.tray_state)
    if tray_state in ("tracking", "searching"):
        headers["X-Tray-State"] = tray_state
    return Response(jpeg, media_type="image/jpeg", headers=headers)
