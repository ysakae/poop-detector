"""ホーム（ダッシュボード）と、記録の詳細が記録の下にあること（#86）を検証する。"""

import re
from pathlib import Path

from support import exchange, login, setup_guide


def page(server, path, cookie):
    status, _, body = exchange(server, "GET", path, headers=cookie, auth=False)
    assert status == 200, path
    return body.decode()


def stat(html, label):
    """大きな数字の部品（_macros.html の stat）から、値と単位を読む。"""
    match = re.search(
        rf'{label}</span><strong class="stat-value">([^<]+)<span class="stat-unit">([^<]+)', html
    )
    assert match, f"{label} の数字がありません"
    return match[1], match[2]


def filled_buttons(html):
    """塗りのボタン（いちばん大事な操作）の数。枠線・文字のボタンは数えない。"""
    return len(re.findall(r'class="button"', html))


def test_home_is_a_dashboard_without_the_label_form(gui):
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    assert 'id="live-frame"' in html
    assert "今日の記録" in html
    assert re.search(r'<a [^>]*href="/review"[^>]*>確認待ち 1件を確認する</a>', html)
    assert 'action="/save"' not in html
    assert 'href="/clips?show=detected"' in html


def test_home_counts_todays_records(gui):
    server, store, event_id = gui
    store.classify(event_id, "feces")
    html = page(server, "/", login(server, role="member"))
    today = re.search(r'aria-labelledby="today-title".*?</section>', html, re.S)[0]
    assert stat(today, "うんち") == ("1", "回")
    assert stat(today, "おしっこ") == ("0", "回")
    # 種類不明は、あるときだけ出す。
    assert "種類不明" not in today
    assert "確認待ちはありません" in html


def test_home_lists_recent_records(gui):
    server, store, event_id = gui
    store.classify(event_id, "urine", note="朝の散歩のあと")
    html = page(server, "/", login(server, role="member"))
    recent = re.search(r'aria-labelledby="recent-title".*?</section>', html, re.S)[0]
    assert "おしっこ" in recent
    assert '<svg class="icon"' in recent
    assert f'href="/records/events?id={event_id}"' in recent


def test_home_without_records_says_so(gui):
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    assert "確定記録はまだありません" in html


def test_record_detail_is_under_records(gui):
    server, _, event_id = gui
    cookie = login(server, role="member")
    html = page(server, f"/records/events?id={event_id}", cookie)
    assert 'action="/save"' in html
    assert event_id in html
    nav = re.search(r'aria-label="メインメニュー".*?</nav>', html, re.S)[0]
    assert re.search(r'aria-current="page">記録', nav)


def test_old_home_links_move_to_the_event_list(gui):
    server, _, event_id = gui
    cookie = login(server, role="member")
    path = f"/?filter=all&id={event_id}"
    status, headers, _ = exchange(server, "GET", path, headers=cookie, auth=False)
    assert status == 301
    assert headers["Location"] == f"/records/events?filter=all&id={event_id}"


def test_record_edit_links_open_the_record_detail(gui):
    server, store, event_id = gui
    store.classify(event_id, "feces")
    html = page(server, "/records", login(server, role="member"))
    assert f'href="/records/events?id={event_id}"' in html


def test_home_has_one_main_action(gui):
    """1画面に主役は1つ（#141）。確認待ちがあれば、それだけを塗りのボタンにする。"""
    server, store, event_id = gui
    cookie = login(server, role="member")
    html = page(server, "/", cookie)
    assert "確認待ち 1件を確認する" in html
    assert filled_buttons(html) == 1
    store.classify(event_id, "feces")
    html = page(server, "/", cookie)
    assert "<div data-review-waiting hidden>" in html
    assert "<p data-review-empty>" in html


def test_home_records_care_in_one_tap(gui):
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    quick = re.search(r'<nav class="quick" aria-label="記録する">.*?</nav>', html, re.S)[0]
    for href, text in [
        ("/care#feeding", "ごはん"),
        ("/care#sheet", "シート交換"),
        ("/weight", "体重"),
        ("/records/new", "トイレ"),
    ]:
        assert re.search(
            rf'<a href="{re.escape(href)}"><svg class="icon".*?</svg>{text}</a>', quick
        )


def test_home_groups_quick_records_and_aligns_the_button_contents(gui):
    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.records.feeding_plans import save_plan
    from poop_detector.timezones import local_now

    server, store, _ = gui
    plan = save_plan(store.database, "19:15")
    save_entry(store.database, CareEntry("", local_now(), "feeding", "家族", "", "", 210))
    html = page(server, "/", login(server, role="member"))
    section = re.search(r'<section [^>]*aria-labelledby="quick-title".*?</section>', html, re.S)
    assert section, "記録操作のカードがありません"
    assert f'name="plan_id" value="{plan}"' in section[0]
    assert "19:15 のごはんを記録" in section[0]
    assert 'name="kind" value="feeding"' in section[0]
    assert "予定外のごはん" in section[0]
    assert 'name="kind" value="sheet"' in section[0]
    assert "シート交換をした" in section[0]
    assert 'aria-label="記録する"' in section[0]
    style = (GUI_DIR / "templates" / "style.css").read_text()
    rule = re.search(r"\.quick-record button\{([^}]*)\}", style)
    assert rule
    assert "justify-content:flex-start" in rule[1]


def test_home_groups_away_and_reports_under_watch(gui, monkeypatch):
    from datetime import timedelta

    from poop_detector.gui import night_routes
    from poop_detector.records.absences import AwayMode
    from poop_detector.records.away_periods import AwayPeriods
    from poop_detector.timezones import local_today

    server, store, _ = gui
    cookie = login(server, role="member")
    night = local_today() - timedelta(days=1)
    away = AwayMode(store.database)

    def watch_panel():
        html = page(server, "/", cookie)
        panel = re.search(r'<section [^>]*aria-labelledby="watch-title".*?</section>', html, re.S)
        assert panel, "見守りのカードがありません"
        return panel[0]

    panel = watch_panel()
    assert "お留守番を始める" in panel
    assert 'href="/digest?' not in panel
    assert 'href="/night?' not in panel
    away.set_away(True)
    assert "在宅に戻す" in watch_panel()
    away.set_away(False)
    finished = AwayPeriods(store.database).latest_finished()
    assert finished is not None
    monkeypatch.setattr(night_routes, "home_night", lambda app: night)
    panel = watch_panel()
    assert f'href="/digest?id={finished.id}"' in panel
    assert f'href="/night?day={night}"' in panel


def test_home_adds_up_todays_food(gui):
    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.timezones import local_now

    server, store, _ = gui
    cookie = login(server, role="member")
    today = re.search(
        r'aria-labelledby="today-title".*?</section>', page(server, "/", cookie), re.S
    )
    assert stat(today[0], "ごはん") == ("0", "g")
    for amount in (305, 250):
        save_entry(store.database, CareEntry("", local_now(), "feeding", "家族", "", "", amount))
    save_entry(store.database, CareEntry("", local_now(), "sheet", "家族", ""))
    today = re.search(
        r'aria-labelledby="today-title".*?</section>', page(server, "/", cookie), re.S
    )
    assert stat(today[0], "ごはん") == ("55.5", "g")


def test_home_shows_unspecified_records_only_when_they_exist(gui):
    from poop_detector.timezones import local_now

    server, store, _ = gui
    store.add_excretion("unspecified", local_now().isoformat())
    html = page(server, "/", login(server, role="member"))
    today = re.search(r'aria-labelledby="today-title".*?</section>', html, re.S)[0]
    assert stat(today, "種類不明") == ("1", "回")


GUI_DIR = Path(__file__).resolve().parents[1] / "src" / "poop_detector" / "gui"


def test_home_live_view_has_video_like_controls(gui):
    """ライブ映像は、動画の画面と同じく映像の下端の操作バーの右に全画面のボタンを持つ。"""
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    controls = re.search(r'<div class="live-controls"[^>]*>(.*?)</div>', html, re.S)
    assert controls, "映像の操作バーがありません"
    button = re.search(r'<button [^>]*id="live-maximize"[^>]*>', controls[1])
    assert button, "全画面のボタンがありません"
    assert 'type="button"' in button[0]
    assert 'aria-label="全画面表示"' in button[0]
    assert 'aria-pressed="false"' in button[0]
    # 文字のボタンではなく、動画の操作バーと同じくアイコンだけにする。
    assert "映像を最大化" not in html
    assert re.search(r'<div class="live-controls"[^>]*\bhidden\b', html)


def test_live_script_supports_fullscreen_and_fallback():
    """全画面の API がない端末（iPhone の Safari）でも、画面いっぱいに広げられる。"""
    script = (GUI_DIR / "static" / "live.js").read_text()
    assert "requestFullscreen" in script
    assert "fullscreenchange" in script
    assert "live-maximized" in script
    assert '"Escape"' in script
    # 動画と同じく、映像のダブルクリックでも全画面を切り替える。
    assert '"dblclick"' in script
    assert "全画面を終了" in script


def test_live_script_keeps_the_screen_awake_while_maximized():
    """最大化の間は Screen Wake Lock で画面を消さず、タブに戻ったら取り直し、戻したら手放す。"""
    script = (GUI_DIR / "static" / "live.js").read_text()
    assert 'navigator.wakeLock.request("screen")' in script
    # Wake Lock のないブラウザーでも動くよう、使う前に確かめる。
    assert '"wakeLock" in navigator' in script
    assert ".release()" in script
    # 画面が隠れるとブラウザーが自動で手放すので、見える状態に戻ったら取り直す。
    visibility = re.search(r'"visibilitychange", \(\) => \{(.*?)\n\}\);', script, re.S)
    assert visibility, "visibilitychange の処理がありません"
    assert "keepAwake" in visibility[1]
    # 最大化の表示を切り替える1か所で、取得と解放を決める。
    shown = re.search(r"function showMaximized\(maximized\) \{(.*?)\n\}", script, re.S)
    assert shown, "showMaximized がありません"
    assert "keepAwake(maximized)" in shown[1]


def test_maximized_live_image_is_not_capped_by_the_figure_height():
    """最大化の間は、figure の画像の高さの上限（62vh）を外して画面いっぱいに広げる。"""
    style = (GUI_DIR / "templates" / "style.css").read_text()
    rule = re.search(r"\.live-view\.live-maximized img\{([^}]*)\}", style)
    assert rule, "最大化した映像のスタイルがありません"
    assert "max-height:none" in rule[1]


def test_home_shows_latest_care_by_occurrence_time(gui):
    from datetime import timedelta

    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.timezones import local_now

    server, store, _ = gui
    cookie = login(server, role="member")
    yesterday = (local_now() - timedelta(days=1)).replace(hour=23, minute=20, second=0)
    old = yesterday.replace(hour=19)
    database = store.database
    save_entry(database, CareEntry("", yesterday, "feeding", "家族A", "", "", 250))
    save_entry(database, CareEntry("", old, "feeding", "家族B", "", "", 100))
    save_entry(database, CareEntry("", yesterday, "sheet", "家族B", ""))
    store.add_excretion("both", yesterday.isoformat())
    store.add_excretion("feces", old.isoformat())
    store.add_excretion("both", (local_now() + timedelta(days=1)).isoformat())

    latest = re.search(
        r'aria-labelledby="last-care-title".*?</section>', page(server, "/", cookie), re.S
    )
    assert latest is not None
    html = latest[0]
    assert html.count("きのう 23:20") == 4
    assert "25 g" in html
    assert "10 g" not in html

    newer = yesterday.replace(hour=23, minute=40)
    save_entry(database, CareEntry("", newer, "feeding", "家族B", ""))
    latest = re.search(
        r'aria-labelledby="last-care-title".*?</section>', page(server, "/", cookie), re.S
    )
    assert latest is not None
    assert "きのう 23:40" in latest[0]
    assert "25 g" not in latest[0]


def test_home_shows_care_without_records_as_empty(gui):
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    latest = re.search(r'aria-labelledby="last-care-title".*?</section>', html, re.S)
    assert latest is not None
    assert latest[0].count("まだ記録がありません") == 4


def test_live_view_comes_first_with_a_short_judgment(gui):
    """カメラで見守っているときは、ライブ映像を先頭に置き、自動判定は短く添える。"""
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    assert html.index('id="live-title"') < html.index('id="review-title"')
    panel = re.search(r'<section [^>]*aria-labelledby="live-title".*?</section>', html, re.S)[0]
    assert "直近の自動判定" in panel
    # 根拠の文は動画の画面で読むので、ホームには出さない。
    assert '<p id="live-reason" hidden>' in panel


def test_home_shows_todays_guide_only_when_available(gui):
    server, store, _ = gui
    cookie = login(server, role="member")
    assert "今日の目安" not in page(server, "/", cookie)
    setup_guide(server, store)
    html = page(server, "/", cookie)
    assert "今日の目安 104 g" in html


def test_home_guide_notes_when_the_advice_has_warnings(gui):
    from datetime import timedelta

    from poop_detector.timezones import local_today

    server, store, _ = gui
    cookie = login(server, role="member")
    setup_guide(server, store)
    assert "確かめてください" not in page(server, "/", cookie)
    with store.database.connect() as db:
        db.execute("UPDATE weights SET day=?", ((local_today() - timedelta(days=20)).isoformat(),))
    html = page(server, "/", cookie)
    assert "今日の目安 104 g（確かめてください）" in html


def test_home_last_care_links_to_editing_each_record(gui):
    """最新のお世話の各行から、その記録を直す画面を開ける。"""
    from datetime import timedelta
    from html import unescape

    from poop_detector.gui.pages import event_url
    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.timezones import local_now

    server, store, _ = gui
    cookie = login(server, role="member")
    yesterday = (local_now() - timedelta(days=1)).replace(hour=23, minute=20, second=0)
    database = store.database
    fed = save_entry(database, CareEntry("", yesterday, "feeding", "家族A", "", "", 250))
    sheet = save_entry(database, CareEntry("", yesterday, "sheet", "家族B", ""))
    both = store.add_excretion("both", yesterday.isoformat())

    latest = re.search(
        r'aria-labelledby="last-care-title".*?</section>', page(server, "/", cookie), re.S
    )
    assert latest is not None
    links = [unescape(href) for href in re.findall(r'href="([^"]+)"', latest[0])]
    day = yesterday.date().isoformat()
    assert links == [
        f"/care?day={day}&id={fed}",
        event_url(both),
        event_url(both),
        f"/care?day={day}&id={sheet}",
    ]


def test_latest_care_times_line_up_with_recent_records(gui):
    """最新のお世話の時刻は、最近の確定記録と同じく右端にそろえる（空の訂正の列を持たない）。"""
    server, _, _ = gui
    html = page(server, "/", login(server, role="member"))
    section = re.search(r'aria-labelledby="last-care-title".*?</section>', html, re.S)
    assert section is not None
    assert '<h2 id="last-care-title">最新のお世話</h2>' in section[0]
    assert '<ul class="timeline day-list latest-care">' in section[0]
    style = (GUI_DIR / "templates" / "style.css").read_text()
    rule = re.search(r"\.latest-care li\{([^}]*)\}", style)
    assert rule, "最新のお世話の列のスタイルがありません"
    assert "grid-template-columns:22px minmax(0,1fr) auto" in rule[1]


def test_date_inputs_drop_the_ios_native_look():
    """iOS の Safari は日付・日時の入力欄を独自に描き、幅・高さ・文字の位置がほかの欄とずれる。

    見た目の既定を外し、値を左寄せにして、ほかの入力欄と同じ箱にそろえる。
    """
    style = (GUI_DIR / "templates" / "style.css").read_text()
    rule = re.search(
        r":is\(input\[type=datetime-local\],input\[type=date\],input\[type=time\]\)\{([^}]*)\}",
        style,
    )
    assert rule, "日付・日時の入力欄の見た目の規則がありません"
    assert "-webkit-appearance:none" in rule[1]
    assert "appearance:none" in rule[1]
    value = re.search(r"input::-webkit-date-and-time-value\{([^}]*)\}", style)
    assert value, "日付の値の位置の規則がありません"
    assert "text-align:left" in value[1]
    assert re.search(r"input::-webkit-datetime-edit\{[^}]*padding:0", style)


def test_empty_date_inputs_keep_their_width():
    """見た目の既定を外すと、iOS では値のない日付・時刻の欄が枠だけに縮むので、最小幅を持たせる。"""
    style = (GUI_DIR / "templates" / "style.css").read_text()
    for kind, width in (("time", "7em"), ("date", "9.5em"), ("datetime-local", "13em")):
        rule = re.search(rf"\ninput\[type={kind}\]\{{([^}}]*)\}}", style)
        assert rule, f"{kind} の欄の最小幅の規則がありません"
        assert f"min-width:{width}" in rule[1]
