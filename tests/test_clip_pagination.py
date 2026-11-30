"""動画の一覧を決まった本数ずつのページに分ける（数千本でも画面を軽く保つ）。"""

import re
from datetime import UTC, datetime, timedelta
from html import unescape

from support import request

from poop_detector.gui.clip_pages import CLIPS_PER_PAGE
from poop_detector.video.clips import ClipStore


def add_clips(root, count, *, label_every=0):
    """新しい順に c0000, c0001, … となる変換済みの動画を count 本入れ、ID を新しい順に返す。"""
    clips = ClipStore(root)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    ids = []
    with clips.connect() as db:
        for index in range(count):
            clip_id = f"{index:032x}"
            label = "none" if label_every and index % label_every == 0 else None
            at = (start - timedelta(minutes=index)).isoformat()
            db.execute(
                "INSERT INTO clips (id, source, requested_at, status, path, duration, label)"
                " VALUES (?, 'manual', ?, 'ready', ?, 30, ?)",
                (clip_id, at, f"clips/{clip_id}.mp4", label),
            )
            ids.append(clip_id)
    return ids


def listed(html):
    """一覧（#clip-list）に並んだ動画の ID。"""
    section = html.split('<nav id="clip-list"', 1)[1].split("</nav>", 1)[0]
    return re.findall(r'<a class="[^"]*" href="/clips\?id=([0-9a-f]{32})', section)


def pager(html):
    """ページ送りのリンク（rel の値 → URL）と、何本目かの表示。"""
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


def test_list_shows_one_page_of_clips_with_links_to_older_ones(gui):
    server, store, _ = gui
    ids = add_clips(store.root, CLIPS_PER_PAGE * 2 + 5)
    first = page(server, "/clips")
    assert listed(first) == ids[:CLIPS_PER_PAGE]
    links, text = pager(first)
    assert links == {"next": "/clips?page=2"}
    assert f"1〜{CLIPS_PER_PAGE}本目" in text
    assert f"{len(ids)}本中" in text
    second = page(server, "/clips?page=2")
    assert listed(second) == ids[CLIPS_PER_PAGE : CLIPS_PER_PAGE * 2]
    assert pager(second)[0] == {"prev": "/clips", "next": "/clips?page=3"}
    last = page(server, "/clips?page=3")
    assert listed(last) == ids[CLIPS_PER_PAGE * 2 :]
    assert pager(last)[0] == {"prev": "/clips?page=2"}
    # ページを開くと、そのページの先頭の動画を選ぶ。
    assert 'id="clip-detail"' in last
    assert f"/clip-video?id={ids[CLIPS_PER_PAGE * 2]}" in last


def test_a_selected_clip_opens_on_its_own_page(gui):
    # 一覧の行のリンクは ID だけを持つ。選んだ動画のページを出せば、選んでも同じページにとどまる。
    server, store, _ = gui
    ids = add_clips(store.root, CLIPS_PER_PAGE + 10)
    html = page(server, f"/clips?id={ids[CLIPS_PER_PAGE + 3]}")
    assert listed(html) == ids[CLIPS_PER_PAGE:]
    assert f'href="/clips?id={ids[CLIPS_PER_PAGE + 3]}" aria-current="true"' in html


def test_out_of_range_pages_fall_back_to_the_nearest_page(gui):
    server, store, _ = gui
    ids = add_clips(store.root, CLIPS_PER_PAGE + 1)
    assert listed(page(server, "/clips?page=0")) == ids[:CLIPS_PER_PAGE]
    assert listed(page(server, "/clips?page=abc")) == ids[:CLIPS_PER_PAGE]
    assert listed(page(server, "/clips?page=99")) == ids[CLIPS_PER_PAGE:]


def test_pages_follow_the_filter(gui):
    server, store, _ = gui
    ids = add_clips(store.root, CLIPS_PER_PAGE * 3, label_every=2)
    unlabeled = [clip_id for index, clip_id in enumerate(ids) if index % 2]
    html = page(server, "/clips?show=unlabeled")
    assert listed(html) == unlabeled[:CLIPS_PER_PAGE]
    links, text = pager(html)
    assert links == {"next": "/clips?show=unlabeled&page=2"}
    assert f"{len(unlabeled)}本中" in text
    assert listed(page(server, "/clips?show=unlabeled&page=2")) == unlabeled[CLIPS_PER_PAGE:]


def test_a_short_list_has_no_pager(gui):
    server, store, _ = gui
    add_clips(store.root, 3)
    assert pager(page(server, "/clips"))[0] == {}
    assert '<div class="pager">' not in page(server, "/clips")


def test_page_links_reload_the_whole_list():
    # 一覧の行は右の欄だけを差し替えるが、ページ送りは一覧ごと読み直す。
    from pathlib import Path

    script = (Path(__file__).parents[1] / "src/poop_detector/gui/static/clips.js").read_text()
    assert '.closest(".pager")' in script


def revision(html):
    return re.search(r'data-clip-revision="([0-9a-f]+)"', html)[1]


def status_revision(server, query):
    import json

    status, body = request(server, "GET", f"/page-status?clips=1&{query}")
    assert status == 200
    return json.loads(body)["clips"]


def test_list_and_status_checks_read_only_the_shown_page(gui, monkeypatch):
    # 全行を読むと、開いている間5秒ごとの更新確認でも数千本分を読み直すことになる。
    server, store, _ = gui
    add_clips(store.root, CLIPS_PER_PAGE + 10)

    def read_everything(*_args, **_kwargs):
        raise AssertionError("動画の台帳の全行を読んだ")

    monkeypatch.setattr(ClipStore, "list", read_everything)
    assert listed(page(server, "/clips?page=2"))
    status_revision(server, "page=2")


def test_the_status_check_follows_the_shown_page(gui):
    server, store, _ = gui
    ids = add_clips(store.root, CLIPS_PER_PAGE * 2 + 5, label_every=3)
    for query in ("", "page=2", "show=unlabeled&page=2", f"id={ids[CLIPS_PER_PAGE + 1]}"):
        html = page(server, f"/clips?{query}")
        assert revision(html) == status_revision(server, query), query
    # 同じページの別の動画を選んでも（clips.js は右の欄だけを差し替える）、更新とみなさない。
    first = revision(page(server, f"/clips?id={ids[1]}"))
    assert status_revision(server, f"id={ids[2]}") == first
    # 見ていないページの動画が変わっても、読み直さない。見ているページなら読み直す。
    ClipStore(store.root).update(ids[CLIPS_PER_PAGE + 1], status="removed")
    assert status_revision(server, f"id={ids[1]}") == first
    ClipStore(store.root).update(ids[3], status="removed")
    assert status_revision(server, f"id={ids[1]}") != first


def test_clips_saved_at_the_same_time_are_split_without_gaps(gui):
    server, store, _ = gui
    clips = ClipStore(store.root)
    with clips.connect() as db:
        for index in range(CLIPS_PER_PAGE + 20):
            db.execute(
                "INSERT INTO clips (id, source, requested_at, status, path, duration) VALUES "
                "(?, 'manual', '2026-11-30T00:00:00+00:00', 'ready', ?, 30)",
                (f"{index:032x}", f"clips/{index:032x}.mp4"),
            )
    first = listed(page(server, "/clips"))
    second = listed(page(server, "/clips?page=2"))
    assert len(first) == CLIPS_PER_PAGE
    assert sorted(first + second) == [f"{index:032x}" for index in range(CLIPS_PER_PAGE + 20)]


def test_status_script_sends_the_shown_page():
    from pathlib import Path

    script = (Path(__file__).parents[1] / "src/poop_detector/gui/static/clip_status.js").read_text()
    assert "location.search" in script
