"""テスト全体で共有する準備処理。"""

import os
import threading
import time

import numpy as np
import pytest

from poop_detector.records.events import Store


@pytest.fixture(autouse=True)
def fixed_local_timezone():
    """実行するマシンのタイムゾーンに左右されないよう、日本時間に固定する。

    テスト中に apply_timezone で TZ を変えても、次のテストへ持ち越さない。
    monkeypatch は他の fixture と共有されるため使わず、自前で戻す。
    """
    before = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Tokyo"
    time.tzset()
    yield
    if before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = before
    time.tzset()


@pytest.fixture(autouse=True)
def fake_advice_judge(monkeypatch):
    """GUI の作業スレッドが本物の CLI を起動しないよう、判定器を偽物にする。"""
    from support import FakeAdvisor

    monkeypatch.setattr(
        "poop_detector.gui.advice_worker.configured_judge",
        lambda config_path: (FakeAdvisor(), "codex", None),
    )
    monkeypatch.setattr(
        "poop_detector.gui.advice_worker.configured_lookup_judge",
        lambda config_path, problem=None: (FakeAdvisor(), "codex", None),
    )


@pytest.fixture(autouse=True)
def no_judge_status_watch(monkeypatch):
    """GUI の見張りのスレッドが本物の CLI で判定器を確かめないよう、見張りを止める。"""
    from contextlib import nullcontext

    monkeypatch.setattr("poop_detector.gui.server.judge_status_watch", lambda app: nullcontext())


@pytest.fixture
def gui(tmp_path, request):
    """一時ディレクトリで動くラベル GUI と、イベントを1件入れた記録を用意する。

    (server, store, event_id) を返し、テストの後にサーバーを止める。
    """
    from poop_detector.gui.server import make_server

    store = Store(tmp_path)
    event = store.record(np.full((50, 50, 3), 150, np.uint8), 0.1, None, 1)
    server = make_server(tmp_path, 0, review_enabled=getattr(request, "param", False))
    # 停止の確認間隔を短くし、テストごとのサーバーの停止を待つ時間を減らす。
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield server, store, event
    server.shutdown()
    server.server_close()
    thread.join()
