"""現在の映像と直近の判定が、ローカルGUIへ表示されることを確認する。"""

import json
import os
import threading
import time
from urllib.parse import quote

import cv2
import numpy as np
import pytest
from support import exchange, request, session_cookie

from poop_detector.capture.live_preview import LivePreview
from poop_detector.gui.assets import asset_url
from poop_detector.video.clip_labels import ClipLabel
from poop_detector.video.clip_reviews import Assessment
from poop_detector.video.clips import ClipStore


def test_combined_gui_keeps_jpeg_in_memory_and_serves_separate_gui(tmp_path, monkeypatch):
    from poop_detector.capture import live_preview

    monkeypatch.setattr(live_preview.time, "monotonic", lambda: 1)
    monitor = LivePreview(tmp_path, in_memory=True)
    standalone = LivePreview(tmp_path)
    frame = np.full((480, 640, 3), 100, np.uint8)

    monitor.request_frame()
    monitor.publish(frame, now=1)
    jpeg, stamp = monitor.latest()
    assert jpeg.startswith(b"\xff\xd8")
    assert monitor.frame_time() == stamp
    assert monitor.latest(after=stamp) is None
    assert not monitor.request_path.exists()
    assert not monitor.frame_path.exists()

    standalone.request_frame()
    monitor.publish(frame, now=2)
    assert standalone.latest()[0] == monitor.latest()[0]
    assert monitor.frame_path.exists()

    # 別プロセス向けの書き出しが失敗しても、同じプロセスの配信は続く。
    def full(*args):
        raise OSError("容量不足")

    monkeypatch.setattr(live_preview, "write_bytes", full)
    monitor.publish(frame, now=3)
    assert monitor.latest(after=stamp) is not None
    stale = time.time() + 4
    monkeypatch.setattr(live_preview.time, "time", lambda: stale)
    assert monitor.latest() is None
    assert monitor.frame_time() is None


def test_live_image_requires_a_viewer_and_expires(gui):
    server, store, _ = gui
    preview = LivePreview(store.root)
    frame = np.zeros((600, 1000, 3), dtype=np.uint8)
    preview.publish(frame, now=0)
    assert not preview.frame_path.exists()

    assert request(server, "GET", "/live/frame")[0] == 503
    preview.publish(frame, now=1)
    status, jpg = request(server, "GET", "/live/frame")
    assert status == 200
    assert cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR).shape == (384, 640, 3)

    stale = time.time() - 20
    os.utime(preview.frame_path, (stale, stale))
    assert request(server, "GET", "/live/frame")[0] == 503
    os.utime(preview.request_path, (stale, stale))
    preview.publish(frame, now=2)
    assert preview.frame_path.stat().st_mtime == stale


def test_home_shows_latest_codex_assessment_and_manual_label(gui):
    server, store, _ = gui
    clip_store = ClipStore(store.root)
    old = clip_store.request()
    latest = clip_store.request()
    for clip_id, label in ((old, "urine"), (latest, "feces")):
        clip_store.update(clip_id, status="ready", duration=10)
        clip_store.assessments.save(
            clip_id, Assessment(label=label, activity="excreting", reason="<根拠>")
        )
    clip_store.labels.save(latest, ClipLabel("none", activity="feeding"))

    status, page = request(server, "GET", "/")
    assert status == 200
    assert "現在のカメラ映像" in page.decode()
    assert f'src="{asset_url("live.js")}"'.encode() in page
    status, response = request(server, "GET", "/live/assessment")
    assert status == 200
    data = json.loads(response)
    assert data["clip_id"] == latest
    assert data["label"] == "うんち"
    assert data["human_label"] == "うんち・おしっこなし"
    assert data["reason"] == "<根拠>"
    assert data["requested_at"]
    assert data["assessed_at"]


def test_live_preview_rejects_other_hosts(gui):
    server, _, _ = gui
    for path in ("/live/frame", "/live/assessment"):
        assert request(server, "GET", path, headers={"Host": "example.com"})[0] == 403


def test_monitoring_command_shares_frames_without_clip_recording(gui, monkeypatch):
    from poop_detector.commands import context
    from poop_detector.detection.roi import ROI
    from poop_detector.detection.scene import save_baseline
    from poop_detector.main import main

    server, store, _ = gui
    monkeypatch.chdir(store.root)
    frame = np.full((60, 100, 3), 190, dtype=np.uint8)
    roi = ROI(0, 0, 1, 1)
    roi.save(store.root / "roi.json")
    save_baseline(store.root / "baseline" / "empty.png", frame, roi)
    config = store.root / "test-config.yaml"
    config.write_text(
        f"data_dir: {store.root}\nclip_enabled: false\nnotifications: false\nfps: 20\n"
    )

    class Camera:
        def __init__(self, source, timeout_ms, retry_seconds):
            self.timeout_ms = timeout_ms
            self.generation = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            time.sleep(0.02)
            return frame.copy()

    monkeypatch.setattr(context, "Camera", Camera)
    monkeypatch.setenv("POOP_RTSP_URL", "test-camera")
    assert request(server, "GET", "/live/frame")[0] == 503
    assert main(["--config", str(config), "run", "--max-frames", "2"]) == 0
    assert request(server, "GET", "/live/frame")[0] == 200


def test_preview_keeps_consecutive_camera_frames(tmp_path):
    preview = LivePreview(tmp_path)
    frame = np.zeros((60, 100, 3), dtype=np.uint8)
    assert preview.read() is None

    for tick in range(5):
        frame.fill(tick * 20)
        preview.publish(frame, now=tick / 20)
        snapshot = preview.read()
        assert snapshot is not None
        jpg, _ = snapshot
        decoded = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        assert decoded[0, 0, 0] == tick * 20


# --- 1枚ずつ取りに来る配信（/live/next） ---


def test_live_next_requires_session_and_same_site(gui):
    server, _, _ = gui
    for headers, auth in (
        ({}, False),
        ({"Host": "example.com"}, True),
        ({"Sec-Fetch-Site": "cross-site"}, True),
    ):
        assert request(server, "GET", "/live/next", headers=headers, auth=auth)[0] == 403


def test_live_next_returns_the_newest_frame_and_waits_for_a_new_one(gui, monkeypatch):
    from poop_detector.gui import live_stream

    monkeypatch.setattr(live_stream, "NEXT_WAIT", 0.3)
    server, store, _ = gui
    preview = LivePreview(store.root)
    frame = np.full((60, 100, 3), 40, dtype=np.uint8)
    # 監視の画像がないときは 503。
    assert exchange(server, "GET", "/live/next")[0] == 503
    assert preview.request_path.exists()  # 監視に書き出しを頼む
    preview.publish(frame)

    status, headers, body = exchange(server, "GET", "/live/next")
    assert status == 200
    assert headers["Content-Type"] == "image/jpeg"
    assert headers["Cache-Control"] == "no-store"
    stamp = headers["X-Frame-Time"]
    decoded = cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_COLOR)
    assert decoded[0, 0, 0] == 40

    # 受け取ったコマより新しいものがなければ、待ってから 204 を返す。
    started = time.monotonic()
    assert exchange(server, "GET", f"/live/next?after={quote(stamp)}")[0] == 204
    assert time.monotonic() - started >= 0.3

    # 待っている間に新しいコマができれば、すぐ返す。
    def publish_later():
        time.sleep(0.1)
        frame.fill(200)
        preview.publish(frame)

    thread = threading.Thread(target=publish_later)
    thread.start()
    status, headers, body = exchange(server, "GET", f"/live/next?after={quote(stamp)}")
    thread.join()
    assert status == 200
    assert headers["X-Frame-Time"] != stamp
    assert cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_COLOR)[0, 0, 0] == 200


def test_live_next_tells_the_tray_state(gui):
    server, store, _ = gui
    preview = LivePreview(store.root)
    preview.request_frame()
    preview.publish(np.zeros((60, 100, 3), dtype=np.uint8))
    preview.set_tray_state("searching")
    assert exchange(server, "GET", "/live/next")[1]["X-Tray-State"] == "searching"


class Camera:
    """監視の代わりに、要求があるときだけ通し番号を描いたコマを書き出す。

    コマの左上に番号を白黒の16ビットで描き、ブラウザーの canvas で読んで遅れを測る。
    """

    BLOCK = 12

    def __init__(self, root, fps=15, size=(360, 640)):
        self.preview = LivePreview(root)
        self.fps = fps
        y, x = np.mgrid[0 : size[0], 0 : size[1]]
        self.base = np.dstack(
            [(x * 0.3 + y * 0.2) % 255, (x * 0.1 + 80) % 255, (y * 0.5 + 40) % 255]
        ).astype(np.int16)
        self.number = 0
        self.running = threading.Event()
        self.running.set()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def frame(self, number):
        # 細かい揺らぎを足して、実際のカメラのコマ（640px で約40KB）に近い大きさにする。
        noise = np.random.default_rng(number).integers(-22, 23, self.base.shape)
        frame = np.clip(self.base + noise, 0, 255).astype(np.uint8)
        for bit in range(16):
            frame[: self.BLOCK, bit * self.BLOCK : (bit + 1) * self.BLOCK] = (
                255 if number >> bit & 1 else 0
            )
        return frame

    def _run(self):
        while not self.stopped.is_set():
            if self.running.is_set():
                self.number += 1
                self.preview.publish(self.frame(self.number))
            time.sleep(1 / self.fps)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stopped.set()
        self.thread.join()


READ_PANEL = """() => {
    const image = document.querySelector('#live-frame');
    const state = {hidden: image.hidden, badge: document.querySelector('#live-age').textContent,
        stale: document.querySelector('#live-age').hasAttribute('data-stale'), number: null};
    if (!image.hidden && image.naturalWidth) {
        const canvas = document.createElement('canvas');
        canvas.width = image.naturalWidth;
        canvas.height = image.naturalHeight;
        const context = canvas.getContext('2d');
        context.drawImage(image, 0, 0);
        let number = 0;
        for (let bit = 0; bit < 16; bit++) {
            if (context.getImageData(bit * 12 + 6, 6, 1, 1).data[0] > 127) number |= 1 << bit;
        }
        state.number = number;
    }
    return state;
}"""
SHOWN = "() => { const i = document.querySelector('#live-frame'); return !i.hidden && i.naturalWidth > 0; }"


def open_home(runtime, server, *, throttle_kbps=None):
    host, port = server.server_address
    url = f"http://{host}:{port}"
    name, value = session_cookie(server)["Cookie"].split("=", 1)
    browser = runtime.chromium.launch()
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.context.add_cookies([{"name": name, "value": value, "url": url}])
    if throttle_kbps:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send(
            "Network.emulateNetworkConditions",
            {
                "offline": False,
                "latency": 150,
                "downloadThroughput": throttle_kbps * 1000 / 8,
                "uploadThroughput": 2_000_000 / 8,
            },
        )
    page.goto(url, wait_until="domcontentloaded")
    return browser, page


def test_live_panel_keeps_up_on_a_slow_connection(gui):
    """外出時の細い回線でも、映像が遅れていかず、消えない（#350 のあとに再発したブラックアウト）。

    1本の接続に流し続ける配信では、送りきれないコマが途中にたまって遅れが1秒に0.5秒ずつ伸び、
    送信が詰まった配信をサーバーが閉じるたびに映像が消えていた。
    """
    playwright = pytest.importorskip("playwright.sync_api")
    server, store, _ = gui
    with Camera(store.root) as camera, playwright.sync_playwright() as runtime:
        browser, page = open_home(runtime, server, throttle_kbps=2000)
        page.wait_for_function(SHOWN, timeout=10000)
        lags = []
        for _ in range(16):
            page.wait_for_timeout(1000)
            state = page.evaluate(READ_PANEL)
            assert not state["hidden"], lags
            lags.append((camera.number - state["number"]) / camera.fps)
        browser.close()
    assert max(lags) < 1.5, lags


def test_live_panel_keeps_the_last_frame_while_the_camera_is_away(gui):
    playwright = pytest.importorskip("playwright.sync_api")
    server, store, _ = gui
    with Camera(store.root) as camera, playwright.sync_playwright() as runtime:
        browser, page = open_home(runtime, server)
        page.wait_for_function(SHOWN, timeout=10000)
        # カメラが止まっても映像を消さず、最後のコマに古さを示す。
        camera.running.clear()
        page.wait_for_function(
            "() => document.querySelector('#live-age').hasAttribute('data-stale')", timeout=10000
        )
        state = page.evaluate(READ_PANEL)
        assert not state["hidden"]
        assert state["badge"].endswith("秒前の映像")
        # 戻れば、取りに行き直して新しいコマを出す。
        camera.running.set()
        page.wait_for_function(
            "() => !document.querySelector('#live-age').hasAttribute('data-stale')", timeout=10000
        )
        assert page.evaluate(READ_PANEL)["number"] > 0
        browser.close()


def test_live_saver_fetches_at_most_two_frames_a_second(gui):
    playwright = pytest.importorskip("playwright.sync_api")
    server, store, _ = gui
    with Camera(store.root), playwright.sync_playwright() as runtime:
        browser, page = open_home(runtime, server)
        page.wait_for_function(SHOWN, timeout=10000)
        playwright.expect(page.locator("#live-saver")).to_have_attribute("aria-pressed", "false")
        page.locator("#live-saver").click()
        playwright.expect(page.locator("#live-saver")).to_have_attribute("aria-pressed", "true")
        page.wait_for_timeout(600)
        times = []
        page.on("request", lambda req: "/live/next" in req.url and times.append(time.monotonic()))
        page.wait_for_timeout(3000)
        browser.close()
    assert 4 <= len(times) <= 7, times
