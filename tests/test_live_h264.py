"""ホームのライブ映像を、カメラの H.264 のまま（断片化 MP4）で届ける経路を確かめる。"""

import threading
from contextlib import closing
from http.client import HTTPConnection

import pytest
from support import (
    FakeProcess,
    camera_like_h264,
    fmp4_fragment,
    fmp4_init,
    login,
    request,
    session_cookie,
)

from poop_detector.capture.h264_relay import H264Relay
from poop_detector.config import Config
from poop_detector.web_address import WebOptions


@pytest.fixture
def h264_gui(tmp_path, monkeypatch):
    """H.264 の中継を有効にした GUI。FFmpeg の代わりに FakeProcess を使う。"""
    from poop_detector.gui import server as gui_server

    processes = []

    def spawn(command, **kwargs):
        processes.append(FakeProcess())
        return processes[-1]

    def relay(source):
        assert source is gui_server._camera_url
        return H264Relay(
            lambda: "rtsp://camera/stream",
            spawn=spawn,
            command=lambda url: [url],
            idle_seconds=0.2,
            retry_seconds=60,
        )

    monkeypatch.setattr(gui_server, "H264Relay", relay)
    server = gui_server.make_server(tmp_path, 0, web=WebOptions(live_h264=True))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield server, processes
    server.shutdown()
    server.server_close()
    thread.join()


def test_setting_is_on_by_default_and_read_from_the_gui_section():
    assert Config().gui_live_h264 is True
    assert WebOptions.from_config(Config()).live_h264 is True
    assert WebOptions.from_config(Config(gui_live_h264=False)).live_h264 is False


def test_h264_route_is_missing_while_disabled(tmp_path):
    from poop_detector.gui import server as gui_server

    server = gui_server.make_server(tmp_path, 0, web=WebOptions(live_h264=False))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        assert server.app.h264 is None
        assert request(server, "GET", "/live/h264")[0] == 404
        _, page = request(server, "GET", "/")
        assert b'data-h264="1"' not in page
    finally:
        server.shutdown()
        server.server_close()


def test_h264_route_requires_session_and_same_site(h264_gui):
    server, processes = h264_gui
    for headers, auth in (
        ({}, False),
        ({"Host": "example.com"}, True),
        ({"Sec-Fetch-Site": "cross-site"}, True),
    ):
        assert request(server, "GET", "/live/h264", headers=headers, auth=auth)[0] == 403
    assert not processes


def test_h264_route_streams_the_init_and_fragments_from_the_latest_keyframe(h264_gui):
    server, processes = h264_gui
    init = fmp4_init()
    frames = [fmp4_fragment(keyframe=index == 1, payload=bytes([index]) * 10) for index in range(3)]

    def camera():
        while not processes:
            threading.Event().wait(0.01)
        processes[0].pipe.write_bytes(init + b"".join(frames))

    threading.Thread(target=camera, daemon=True).start()
    with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
        conn.request("GET", "/live/h264", headers=session_cookie(server))
        response = conn.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == "video/mp4"
        assert response.getheader("X-Live-Codec") == "avc1.640028"
        assert response.getheader("Cache-Control") == "no-store"
        # 映像は少しずつ流すので、圧縮でまとめて遅らせない。
        assert response.getheader("Content-Encoding") is None
        expected = init + frames[1] + frames[2]
        assert response.read(len(expected)) == expected
        later = fmp4_fragment(keyframe=False, payload=b"later")
        processes[0].pipe.write_bytes(later)
        assert response.read(len(later)) == later


def test_h264_route_reports_unavailable_when_the_camera_does_not_answer(h264_gui):
    server, processes = h264_gui

    def camera():
        while not processes:
            threading.Event().wait(0.01)
        processes[0].pipe.close_writer()

    threading.Thread(target=camera, daemon=True).start()
    # ブラウザーはこの応答で、JPEG を1枚ずつ取りに行く方式へ戻る。
    assert request(server, "GET", "/live/h264")[0] == 503


def test_media_from_blob_urls_is_allowed_for_media_source():
    from poop_detector.gui.asgi import SECURITY_HEADERS

    assert "media-src 'self' blob:" in SECURITY_HEADERS["Content-Security-Policy"]


def test_home_offers_the_h264_player_with_the_jpeg_fallback(h264_gui):
    server, _ = h264_gui
    _, page = request(server, "GET", "/")
    assert b'data-h264="1"' in page
    assert b'id="live-video"' in page
    assert b'id="live-frame"' in page
    assert b"live_h264.js" in page
    status, script = request(server, "GET", "/assets/live_h264.js")
    assert status == 200
    for needle in (b"ManagedMediaSource", b"disableRemotePlayback", b"/live/h264"):
        assert needle in script


@pytest.fixture
def ffmpeg_gui(tmp_path, monkeypatch):
    """本物の FFmpeg で人工の映像を実時間で流し、カメラの代わりにする GUI。"""
    from poop_detector.capture.h264_relay import ffmpeg_command
    from poop_detector.gui import server as gui_server

    source = camera_like_h264(tmp_path / "camera.mp4", "640x360")

    def command(url):
        # RTSP の代わりに、ファイルを実時間（-re）で繰り返し読む。
        line = ffmpeg_command(url)
        at = line.index("-rtsp_transport")
        line[at : at + 2] = ["-re", "-stream_loop", "-1"]
        return line

    monkeypatch.setattr(
        gui_server, "H264Relay", lambda _: H264Relay(lambda: str(source), command=command)
    )
    server = gui_server.make_server(tmp_path / "data", 0, web=WebOptions(live_h264=True))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def _open_home(runtime, server):
    host, port = server.server_address
    url = f"http://{host}:{port}"
    name, value = session_cookie(server)["Cookie"].split("=", 1)
    browser = runtime.chromium.launch()
    page = browser.new_page()
    page.context.add_cookies([{"name": name, "value": value, "url": url}])
    return browser, page, url


def test_browser_plays_the_camera_h264_through_media_source(ffmpeg_gui):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser, page, url = _open_home(runtime, ffmpeg_gui)
        if not page.evaluate("MediaSource.isTypeSupported('video/mp4; codecs=\"avc1.64001E\"')"):
            browser.close()
            pytest.skip("このブラウザーは H.264 を再生できません")
        page.goto(url, wait_until="domcontentloaded")
        playwright.expect(page.locator("#live-video")).to_be_visible(timeout=15000)
        assert page.locator("#live-frame").is_hidden()
        page.wait_for_function(
            "() => document.querySelector('#live-video').currentTime > 1.5", timeout=10000
        )
        size = page.evaluate(
            "[document.querySelector('#live-video').videoWidth,"
            " document.querySelector('#live-video').videoHeight]"
        )
        assert size == [640, 360]
        # 再生は実時間に追いつき、遅れを溜めない。
        lag = page.evaluate(
            """() => {
                const video = document.querySelector('#live-video');
                return video.buffered.end(video.buffered.length - 1) - video.currentTime;
            }"""
        )
        assert lag < 1.5
        playwright.expect(page.locator("#live-frame-status")).to_contain_text("H.264")
        browser.close()


# H.264 を再生できないブラウザーでも live.js の切り替えを確かめるための偽のプレーヤー。
# start を呼ばれたら、すぐ再生が始まったと知らせる。
FAKE_PLAYER = """window.liveH264 = {
    supported: () => true,
    start(video, handlers) { window.setTimeout(() => handlers.onPlaying(), 50); },
    stop() {},
};"""


def test_saver_button_is_hidden_while_h264_plays(h264_gui):
    playwright = pytest.importorskip("playwright.sync_api")
    server, _ = h264_gui
    with playwright.sync_playwright() as runtime:
        browser, page, url = _open_home(runtime, server)
        page.route(
            "**/assets/live_h264.js*",
            lambda route: route.fulfill(content_type="text/javascript", body=FAKE_PLAYER),
        )
        page.goto(url, wait_until="domcontentloaded")
        playwright.expect(page.locator("#live-frame-status")).to_contain_text("H.264")
        # H.264 は節約しても通信が減らない（JPEG の2コマより軽い）ので、ボタンを出さない。
        playwright.expect(page.locator("#live-saver")).to_be_hidden()
        browser.close()


def test_browser_falls_back_to_jpeg_when_h264_is_unavailable(ffmpeg_gui):
    playwright = pytest.importorskip("playwright.sync_api")
    import numpy as np

    from poop_detector.capture.live_preview import LivePreview

    preview = LivePreview(ffmpeg_gui.app.root)
    frame = np.full((60, 100, 3), 190, dtype=np.uint8)
    stopped = threading.Event()

    def monitor():
        while not stopped.is_set():
            preview.publish(frame)
            stopped.wait(0.05)

    threading.Thread(target=monitor, daemon=True).start()
    try:
        with playwright.sync_playwright() as runtime:
            browser, page, url = _open_home(runtime, ffmpeg_gui)
            page.route("**/live/h264*", lambda route: route.fulfill(status=503, body="x"))
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                    const image = document.querySelector('#live-frame');
                    return !image.hidden && image.naturalWidth === 100;
                }""",
                timeout=10000,
            )
            assert page.locator("#live-video").is_hidden()
            # JPEG に戻ったら、コマ数を抑える「通信を節約」を選べる。
            playwright.expect(page.locator("#live-saver")).to_be_visible()
            browser.close()
    finally:
        stopped.set()


def test_h264_stream_ends_when_the_session_is_revoked_or_the_camera_stalls(h264_gui, monkeypatch):
    from poop_detector.gui import live_h264

    monkeypatch.setattr(live_h264, "SESSION_CHECK_INTERVAL", 0.1)
    monkeypatch.setattr(live_h264, "WAIT_SECONDS", 0.05)
    server, processes = h264_gui
    init = fmp4_init()
    key = fmp4_fragment(keyframe=True, payload=b"k")

    def camera(count):
        while len(processes) < count:
            threading.Event().wait(0.01)
        processes[-1].pipe.write_bytes(init + key)

    cookie = login(server)  # 取り消すので、ほかのテストと共有しない
    threading.Thread(target=camera, args=(1,), daemon=True).start()
    with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
        conn.request("GET", "/live/h264", headers=cookie)
        response = conn.getresponse()
        assert response.read(len(init + key)) == init + key
        server.app.sessions.revoke(cookie["Cookie"].split("=", 1)[1])
        assert response.read() == b""

    assert processes[0].killed.wait(2)  # 見る人がいなくなったので止まった
    monkeypatch.setattr(live_h264, "STALL_SECONDS", 0.2)
    threading.Thread(target=camera, args=(2,), daemon=True).start()
    with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
        conn.request("GET", "/live/h264", headers=session_cookie(server))
        response = conn.getresponse()
        # 映像が届かなくなったら、配信を終える（ブラウザーがつなぎ直す）。
        assert response.read() == init + key
