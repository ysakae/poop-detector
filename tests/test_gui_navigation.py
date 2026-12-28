"""画面の共通の枠（ナビゲーション、ログイン中の人、監視の状態）と、管理の画面の URL（#86）を検証する。"""

import re

import pytest
from support import exchange, login

from poop_detector.capture.live_preview import LivePreview
from poop_detector.gui.assets import asset_url

MEMBER_SECTIONS = {
    "/": "ホーム",
    "/review": "確認待ち",
    "/records": "記録",
    "/care": "お世話",
    "/clips": "動画",
    "/activity": "行動マップ",
    "/sleep": "睡眠",
}
# 「お世話」の中の画面。メインメニューには「お世話」だけを出し、中をタブで切り替える。
CARE_PAGES = {
    "/care": "記録",
    "/weight": "体重",
    "/advice": "ごはんの相談",
    "/advice/foods": "フード",
}
ADMIN_PAGES = {
    "/manage": "稼働状況",
    "/manage/setup": "初回セットアップ",
    "/manage/areas": "範囲の登録",
    "/manage/settings": "設定",
    "/manage/checks": "確認と診断",
    "/manage/storage": "動画の保存",
    "/manage/users": "ユーザー",
    "/manage/invite": "招待",
    "/manage/audit": "監査ログ",
    "/manage/models": "判定器とモデル",
    "/manage/export": "書き出しとバックアップ",
}
MOVED = {
    "/clips/storage": "/manage/storage",
    "/account/users": "/manage/users",
    "/account/invite": "/manage/invite",
    "/account/audit": "/manage/audit",
}


def page(server, path, cookie):
    status, _, body = exchange(server, "GET", path, headers=cookie, auth=False)
    assert status == 200
    return body.decode()


def nav_of(html, label):
    match = re.search(rf'<nav[^>]*aria-label="{label}"[^>]*>(.*?)</nav>', html, re.S)
    assert match, f"{label} がありません"
    return match[1]


@pytest.mark.parametrize("path", sorted(MEMBER_SECTIONS))
def test_every_page_shows_the_main_navigation(gui, path):
    server, _, _ = gui
    html = page(server, path, login(server, "家族B", role="member"))
    nav = nav_of(html, "メインメニュー")
    for href, text in MEMBER_SECTIONS.items():
        assert f'href="{href}"' in nav
        assert text in nav
    assert 'href="/manage"' not in nav
    # いまいる場所だけに印を付ける。
    assert nav.count('aria-current="page"') == 1
    # 確認待ちには件数が付く（<span class="badge">）。
    current = re.search(r'<a [^>]*aria-current="page"[^>]*>([^<]+)', nav)[1]
    assert current == MEMBER_SECTIONS[path]


def test_sub_pages_mark_their_section(gui):
    server, _, _ = gui
    html = page(server, "/clips?id=x", login(server, role="member"))
    current = re.search(r'aria-current="page"[^>]*>([^<]+)</a>', nav_of(html, "メインメニュー"))
    assert current[1] == "動画"


@pytest.mark.parametrize(
    ("path", "tab"),
    [
        ("/advice/thread?id=x", "/advice"),
        ("/advice/foods", "/advice/foods"),
        ("/weight?id=x", "/weight"),
        ("/care?day=2026-11-21", "/care"),
    ],
)
def test_care_pages_mark_the_care_section_and_their_tab(path, tab):
    from poop_detector.gui.navigation import Viewer, frame_for

    frame = frame_for(Viewer("家族", False, path, lambda: "connected", lambda: 0))
    assert [item.text for item in frame.menu if item.current] == ["お世話"]
    assert [item.href for item in frame.section_tabs] == list(CARE_PAGES)
    # /advice/foods は /advice の下にあるが、フードのタブだけに印を付ける。
    assert [item.href for item in frame.section_tabs if item.current] == [tab]
    assert [item.href for item in frame.tabs if item.current] == ["/care"]


@pytest.mark.parametrize("path", sorted(CARE_PAGES))
def test_care_pages_show_their_tabs(gui, path):
    server, _, _ = gui
    html = page(server, path, login(server, "家族B", role="member"))
    current = re.search(r'aria-current="page"[^>]*>([^<]+)</a>', nav_of(html, "メインメニュー"))
    assert current[1] == "お世話"
    tabs = nav_of(html, "お世話の中の画面")
    assert re.findall(r'<a href="([^"]+)"', tabs) == list(CARE_PAGES)
    assert re.search(r'href="([^"]+)" aria-current="page"', tabs)[1] == path
    for text in CARE_PAGES.values():
        assert text in tabs


def test_other_pages_have_no_section_tabs(gui):
    server, _, _ = gui
    html = page(server, "/clips", login(server, role="member"))
    assert 'aria-label="お世話の中の画面"' not in html


def test_header_shows_who_is_logged_in(gui):
    server, _, _ = gui
    html = page(server, "/records", login(server, "家族B", role="member"))
    assert '<a href="/account">家族Bさん</a>' in html
    assert 'href="/logout"' in html


def test_admins_see_the_management_section(gui):
    server, _, _ = gui
    admin = login(server, "管理者")
    nav = nav_of(page(server, "/", admin), "メインメニュー")
    assert 'href="/manage"' in nav
    html = page(server, "/manage/users", admin)
    current = re.search(r'aria-current="page"[^>]*>([^<]+)</a>', nav_of(html, "メインメニュー"))
    assert current[1] == "管理"


# 管理のメニューの5つのまとまりと、その中の画面。
MANAGEMENT_GROUPS = {
    "稼働状況": ["/manage"],
    "カメラと範囲": ["/manage/areas", "/manage/checks", "/manage/setup"],
    "判定と録画": ["/manage/models", "/manage/storage"],
    "設定とデータ": ["/manage/settings", "/manage/export"],
    "家族": ["/manage/users", "/manage/invite", "/manage/audit"],
}


def group_of(path):
    return next(name for name, pages in MANAGEMENT_GROUPS.items() if path in pages)


@pytest.mark.parametrize("path", sorted(ADMIN_PAGES))
def test_management_menu_is_five_groups(gui, path):
    server, _, _ = gui
    html = page(server, path, login(server))
    sub = nav_of(html, "管理のメニュー")
    links = re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', sub)
    assert links == [(pages[0], name) for name, pages in MANAGEMENT_GROUPS.items()]
    current = re.search(r'aria-current="page"[^>]*>([^<]+)</a>', sub)
    assert current[1] == group_of(path)


@pytest.mark.parametrize("path", sorted(ADMIN_PAGES))
def test_pages_of_a_group_are_tabs(gui, path):
    server, _, _ = gui
    html = page(server, path, login(server))
    pages = MANAGEMENT_GROUPS[group_of(path)]
    if len(pages) == 1:
        # 画面が1つだけのまとまりには、タブを出さない。
        assert 'aria-label="管理の中の画面"' not in html
        return
    tabs = nav_of(html, "管理の中の画面")
    assert re.findall(r'<a href="([^"]+)"', tabs) == pages
    current = re.search(r'href="([^"]+)" aria-current="page"', tabs)
    assert current[1] == path


def test_every_management_page_belongs_to_one_group():
    from poop_detector.gui.navigation import MANAGEMENT_PAGES

    grouped = [href for pages in MANAGEMENT_GROUPS.values() for href in pages]
    assert sorted(grouped) == sorted(href for href, _ in MANAGEMENT_PAGES)


def test_tray_exchange_is_part_of_the_area_registration(gui):
    server, _, _ = gui
    html = page(server, "/manage/areas/tray", login(server))
    tabs = nav_of(html, "管理の中の画面")
    assert re.search(r'href="/manage/areas" aria-current="page">範囲の登録', tabs)


def test_pages_under_a_management_page_keep_its_group(gui):
    server, _, _ = gui
    html = page(server, "/manage/export/summary", login(server))
    current = re.search(r'aria-current="page"[^>]*>([^<]+)</a>', nav_of(html, "管理のメニュー"))
    assert current[1] == "設定とデータ"


def test_monitor_status_appears_in_the_header(gui):
    server, _, _ = gui
    cookie = login(server, role="member")
    assert "監視：停止中または未確認" in page(server, "/records", cookie)
    LivePreview(server.app.root).pulse(True)
    assert "監視：稼働中" in page(server, "/records", cookie)
    LivePreview(server.app.root).pulse(False)
    assert "監視：カメラを再接続中" in page(server, "/records", cookie)


def test_pages_without_login_have_no_navigation(gui):
    server, _, _ = gui
    # 127.0.0.1 で開くと localhost へ移すので、localhost で開く。
    host = {"Host": f"localhost:{server.server_address[1]}"}
    status, _, body = exchange(server, "GET", "/login", headers=host, auth=False)
    assert status == 200
    assert "メインメニュー" not in body.decode()


@pytest.mark.parametrize(("old", "new"), sorted(MOVED.items()))
def test_old_bookmarks_move_to_the_management_section(gui, old, new):
    server, _, _ = gui
    status, headers, _ = exchange(
        server, "GET", old + "?days=30", headers=login(server), auth=False
    )
    assert status == 301
    assert headers["Location"] == new + "?days=30"


def test_logout_page_points_to_the_login_screen(gui):
    server, _, _ = gui
    cookie = login(server, role="member")
    html = page(server, "/logout", cookie)
    token = re.search(r'name="csrf" value="([^"]+)"', html)[1]
    form = {"Content-Type": "application/x-www-form-urlencoded", **cookie}
    status, _, body = exchange(server, "POST", "/logout", f"csrf={token}", form, auth=False)
    assert status == 200
    assert "トークン" not in body.decode()
    assert 'href="/login"' in body.decode()


# スマートフォンの幅で画面の下に出すタブ（#141）。主な4つを並べ、ほかは「その他」にまとめる。
# 動画は、ラベル付けの入口を確認待ちに寄せたので「その他」に置く（#180）。
TABS = {"/": "ホーム", "/review": "確認待ち", "/records": "記録", "/care": "お世話"}
MORE = {
    "/clips": "動画",
    "/activity": "行動マップ",
    "/sleep": "睡眠",
    "/account": "自分の設定",
    "/logout": "ログアウト",
}


def test_tab_bar_shows_four_places_and_gathers_the_rest(gui):
    server, _, _ = gui
    tabs = nav_of(page(server, "/", login(server, "家族B", role="member")), "タブ")
    bar, more = tabs.split("<details", 1)
    for href, text in TABS.items():
        assert re.search(rf'<a href="{href}"[^>]*><svg class="icon".*?</svg>{text}', bar), text
    assert re.search(r'<a href="/" aria-current="page">', bar)
    assert "その他" in more
    for href, text in MORE.items():
        assert f'href="{href}"' not in bar
        assert re.search(rf'<a href="{href}"[^>]*><svg class="icon".*?</svg>{text}', more), text
    assert 'href="/manage"' not in tabs
    # いまいる場所が「その他」の中でなければ、「その他」には印を付けない。
    assert 'class="tab-more current"' not in tabs


def test_tab_bar_marks_more_when_the_place_is_inside_it(gui):
    server, _, _ = gui
    tabs = nav_of(page(server, "/clips", login(server, role="member")), "タブ")
    assert 'class="tab-more current"' in tabs
    assert re.search(r'<a href="/clips" aria-current="page">', tabs)
    assert tabs.count('aria-current="page"') == 1


def test_tab_bar_gives_admins_the_management_section(gui):
    server, _, _ = gui
    tabs = nav_of(page(server, "/manage/users", login(server, "管理者")), "タブ")
    assert re.search(r'<a href="/manage" aria-current="page"><svg class="icon".*?</svg>管理', tabs)
    assert 'class="tab-more current"' in tabs


def test_tab_bar_counts_pending_reviews(gui):
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    in_menu = '<span class="badge">' in nav_of(html, "メインメニュー")
    assert ('<span class="badge">' in nav_of(html, "タブ")) == in_menu


def test_pages_without_login_have_no_tab_bar(gui):
    server, _, _ = gui
    host = {"Host": f"localhost:{server.server_address[1]}"}
    _, _, body = exchange(server, "GET", "/login", headers=host, auth=False)
    assert 'aria-label="タブ"' not in body.decode()


def test_every_menu_icon_exists():
    from poop_detector.gui.icons import ICONS
    from poop_detector.gui.navigation import Viewer, frame_for

    frame = frame_for(Viewer("管理者", True, "/", lambda: "connected", lambda: 2))
    items = (*frame.tabs, *frame.more)
    assert [item.text for item in frame.tabs] == list(TABS.values())
    assert [item.text for item in frame.more] == [
        "動画",
        "行動マップ",
        "睡眠",
        "管理",
        "自分の設定",
        "ログアウト",
    ]
    assert all(item.icon in ICONS for item in items)
    assert frame.tabs[1].badge == 2
    assert not frame.more_current


# ログイン・登録・ログアウト・エラーの画面（#141）。犬の絵と、主な操作1つのカードで見せる。
def entry_card(html):
    match = re.search(r'<div class="card entry">.*?</div>\s*(?:<script|</main>)', html, re.S)
    assert match, "入口のカードがありません"
    return match[0]


def test_login_page_is_a_friendly_card(gui):
    server, _, _ = gui
    host = {"Host": f"localhost:{server.server_address[1]}"}
    _, _, body = exchange(server, "GET", "/login", headers=host, auth=False)
    card = entry_card(body.decode())
    assert f'<img src="{asset_url("dog-basket.webp")}" alt="" width="128" height="128">' in card
    assert 'data-passkey="login"' in card
    assert len(re.findall(r"<button", card)) == 1


def test_enrollment_error_page_is_a_card_with_a_way_back(gui):
    server, _, _ = gui
    host = {"Host": f"localhost:{server.server_address[1]}"}
    status, _, body = exchange(server, "GET", "/enroll?code=wrong", headers=host, auth=False)
    assert status == 400
    card = entry_card(body.decode())
    assert "登録用 URL を使えません" in card
    assert 'href="/login"' in card
    assert "/assets/dog-basket.webp" in card


def test_logout_page_explains_how_to_come_back(gui):
    server, _, _ = gui
    html = page(server, "/logout", login(server, role="member"))
    card = entry_card(html)
    assert "トークン" not in html
    assert "パスキー" in card
    assert 'href="/"' in card


# メニューの操作を助けるスクリプト（#163）。動かなくても、開閉とリンクはそのまま使える。
def test_menu_script_is_loaded_only_for_signed_in_pages(gui):
    server, _, _ = gui
    tag = f'<script src="{asset_url("menu.js")}" defer></script>'
    assert tag in page(server, "/", login(server, role="member"))
    host = {"Host": f"localhost:{server.server_address[1]}"}
    _, _, body = exchange(server, "GET", "/login", headers=host, auth=False)
    assert tag not in body.decode()


def test_menu_script_is_served_to_signed_in_people(gui):
    server, _, _ = gui
    cookie = login(server, role="member")
    status, headers, body = exchange(server, "GET", "/assets/menu.js", headers=cookie, auth=False)
    assert status == 200
    assert headers["Content-Type"] == "text/javascript; charset=utf-8"
    script = body.decode()
    # 「その他」は外側を押す・Esc で閉じ、管理のメニューは開いている項目まで送る。
    for needle in ('".tab-more"', '"Escape"', '".sub-menu"', "scrollLeft"):
        assert needle in script, needle
    assert exchange(server, "GET", "/assets/menu.js", auth=False)[0] == 403


# iOS で、下のタブ（position: fixed）が画面の下端から浮く不具合への対策。
# レイアウトの表示領域が見えている範囲より短く残ったときだけ、そのずれの分だけタブを下げる。
def test_menu_script_keeps_tab_bar_at_bottom_of_visual_viewport(gui):
    server, _, _ = gui
    cookie = login(server, role="member")
    _, _, body = exchange(server, "GET", "/assets/menu.js", headers=cookie, auth=False)
    script = body.decode()
    for needle in (
        '".tab-bar"',
        "visualViewport",
        "offsetTop",
        "getBoundingClientRect",
        "translateY",
    ):
        assert needle in script, needle


# ホーム画面に追加したアプリ（iOS）で、表示領域の高さが縮んだまま残り、
# アプリを終了するまで下のタブが浮く不具合への対策。縮む前の高さを画面をまたいで覚え、
# 縮んだ分だけタブを下げる。文字を入力している間（キーボードが出ている間）は動かさない。
def test_menu_script_keeps_tab_bar_down_when_standalone_viewport_shrinks(gui):
    server, _, _ = gui
    cookie = login(server, role="member")
    _, _, body = exchange(server, "GET", "/assets/menu.js", headers=cookie, auth=False)
    script = body.decode()
    for needle in (
        "(display-mode: standalone)",
        "sessionStorage",
        "innerHeight",
        "activeElement",
    ):
        assert needle in script, needle
