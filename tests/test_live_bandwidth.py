"""ライブ映像の通信を抑える工夫（新しいコマを待つ、コマ数の上限、見えない間は止める、映像の古さ）を検証する。"""

import asyncio
import re
import time
from pathlib import Path

from support import exchange, login

from poop_detector.gui import live_stream

STATIC = Path(__file__).resolve().parents[1] / "src" / "poop_detector" / "gui" / "static"


class FramePreview:
    """数えた回数だけ新しいコマを返す偽のライブ映像。frames を超えると None を返す。"""

    def __init__(self, frames=0):
        self.frames = frames
        self.calls = 0
        self.requests = 0

    def request_frame(self):
        self.requests += 1

    def latest(self, last_stamp):
        self.calls += 1
        if self.calls > self.frames:
            return None
        return b"jpeg", str(self.calls)


def test_next_frame_waits_only_as_long_as_asked():
    # 新しいコマがなければ、指定した秒数だけ待って None を返す（その間も監視に書き出しを頼む）。
    preview = FramePreview()
    started = time.monotonic()
    assert asyncio.run(live_stream.next_frame(preview, "1", 0.2)) is None
    assert 0.2 <= time.monotonic() - started < 1
    assert preview.requests == 1
    # すぐ返せるコマがあれば待たない。
    started = time.monotonic()
    assert asyncio.run(live_stream.next_frame(FramePreview(1), None, 5)) == (b"jpeg", "1")
    assert time.monotonic() - started < 0.5


def test_live_panel_offers_a_data_saver(gui):
    server, _, _ = gui
    status, _, body = exchange(server, "GET", "/", headers=login(server), auth=False)
    assert status == 200
    panel = re.search(
        r'<section [^>]*aria-labelledby="live-title".*?</section>', body.decode(), re.S
    )
    assert panel
    actions = re.search(r'<div class="live-heading">(.*?)</div>', panel[0], re.S)
    assert actions, "映像の見出しに操作欄がありません"
    assert 'id="live-title"' in actions[1]
    assert re.search(r'<button[^>]*id="live-saver"[^>]*aria-pressed="false"[^>]*>', actions[1])
    assert 'id="live-age"' in panel[0]


def test_script_pauses_off_screen_and_lowers_the_frame_rate():
    script = (STATIC / "live.js").read_text("utf-8")
    # 画面から外れたら受け取りを止める。
    assert "IntersectionObserver" in script
    # データセーバーや遅い回線では、コマ数を落とす。1枚ずつ取りに行き、遅れをためない。
    for needle in ("saveData", "effectiveType", "SAVER_FPS"):
        assert needle in script
    # 「通信を節約」の選択は端末ごとに覚える（読めない環境でも動く）。
    assert "localStorage" in script
    assert "try {" in script
    assert "/live/next?after=" in script
    # 映像が古いときは、何秒前の映像かを出す。
    assert "秒前の映像" in script
