"""確認待ちの画面を決まった件数ずつのページに分け、動画の台帳の全行を読まない。"""

import re
from datetime import UTC, datetime, timedelta
from html import unescape

from support import request

from poop_detector.gui.review_routes import REVIEW_PER_PAGE
from poop_detector.video.clips import ClipStore


def add_waiting(root, count, *, scene="s1"):
    """確認待ちになる変換済みの動画を count 本入れ、ID を新しい順に返す。"""
    clips = ClipStore(root)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    ids = []
    with clips.connect() as db:
        for index in range(count):
            clip_id = f"{index:032x}"
            db.execute(
                "INSERT INTO clips (id, source, requested_at, status, path, duration,"
                " scene_signature) VALUES (?, 'manual', ?, 'ready', ?, 30, ?)",
                (
                    clip_id,
                    (start - timedelta(minutes=index)).isoformat(),
                    f"clips/{clip_id}.mp4",
                    scene,
                ),
            )
            ids.append(clip_id)
    return ids


def listed(html):
    return re.findall(r'<li><a href="/clips\?id=([0-9a-f]{32})&amp;from=review"', html)


def pager(html):
    match = re.search(r'<div class="pager">(.*?)</div>', html, re.S)
    if match is None:
        return {}, ""
    links = {
        rel: unescape(url) for url, rel in re.findall(r'href="([^"]+)" rel="(prev|next)"', match[1])
    }
    return links, re.sub(r"<[^>]+>", "", match[1])


def page(server, path):
    status, body = request(server, "GET", path)
    assert status == 200, path
    return body.decode()


def test_review_shows_one_page_with_links_to_older_items(gui):
    server, store, event_id = gui
    store.update(event_id, feedback=0)
    ids = add_waiting(store.root, REVIEW_PER_PAGE * 2 + 5)
    first = page(server, "/review")
    assert f"確認待ち {len(ids)}件" in first
    assert listed(first) == ids[:REVIEW_PER_PAGE]
    links, text = pager(first)
    assert links == {"next": "/review?page=2"}
    assert f"1〜{REVIEW_PER_PAGE}件目" in text
    assert f"{len(ids)}件中" in text
    second = page(server, "/review?page=2")
    assert listed(second) == ids[REVIEW_PER_PAGE : REVIEW_PER_PAGE * 2]
    assert pager(second)[0] == {"prev": "/review", "next": "/review?page=3"}
    assert listed(page(server, "/review?page=3")) == ids[REVIEW_PER_PAGE * 2 :]
    assert listed(page(server, "/review?page=99")) == ids[REVIEW_PER_PAGE * 2 :]
    assert listed(page(server, "/review?page=abc")) == ids[:REVIEW_PER_PAGE]


def test_a_short_review_has_no_pager(gui):
    server, store, _ = gui
    add_waiting(store.root, 3)
    assert '<div class="pager">' not in page(server, "/review")


def test_review_pages_do_not_read_every_clip(gui, monkeypatch):
    # 画角ごとのまとめと戻す操作も、確認待ちに関わる行と列だけを読む。
    server, store, _ = gui
    add_waiting(store.root, 5, scene="old")
    clips = ClipStore(store.root)
    with clips.connect() as db:
        db.execute(
            "INSERT INTO clips (id, source, requested_at, status, path, duration, scene_signature)"
            " VALUES (?, 'manual', '2026-12-01T00:00:00+00:00', 'ready', 'clips/n.mp4', 30, 'new')",
            ("f" * 32,),
        )
    clips.dismissals.dismiss([f"{0:032x}"])

    def read_everything(*_args, **_kwargs):
        raise AssertionError("動画の台帳の全行を読んだ")

    monkeypatch.setattr(ClipStore, "list", read_everything)
    html = page(server, "/review")
    assert "画角ごとの確認待ち" in html
    assert request(server, "GET", "/review/dismiss?scene=old")[0] == 200
