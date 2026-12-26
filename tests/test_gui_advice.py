"""フードの画面（カロリー探しと手入力）を検証する。"""

import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from support import exchange, first_user, login, request, setup_guide, submit

from poop_detector.features.advice.jobs import LookupResult, finish_lookup
from poop_detector.records.foods import active_foods, recent_lookups

PAGE = "/advice/foods"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
URL = "https://example.com/puppy"


@pytest.fixture
def judge_ready(monkeypatch):
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)


def test_food_lookup_draft_then_confirm(gui, judge_ready):
    server, store, _ = gui
    assert "カロリーを探す</button>" in request(server, "GET", PAGE)[1].decode()
    assert submit(server, "/advice/foods/lookup", {"name": "○○パピー"}, page=PAGE)[0] == 303
    (lookup,) = recent_lookups(store.database)
    assert lookup.status == "queued"
    now = datetime.now(UTC)
    with store.database.connect() as db:
        db.execute(
            "UPDATE food_lookups SET status='running', started_at=? WHERE id=?",
            (now.isoformat(), lookup.id),
        )
    finish_lookup(
        store.database, lookup.id, LookupResult("○○パピー", "○○社", 3855, URL, "袋の表示"), now
    )
    html = request(server, "GET", PAGE)[1].decode()
    assert "385.5" in html
    assert f'<a href="{URL}" rel="noopener noreferrer" target="_blank">{URL}</a>' in html
    fields = {"name": "○○パピー", "kcal": "385.5", "source_url": URL}
    assert submit(server, PAGE, fields, page=PAGE)[0] == 303
    (food,) = active_foods(store.database)
    assert (food.name, food.kcal_dk, food.source_url) == ("○○パピー", 3855, URL)
    assert "385.5 kcal/100g" in request(server, "GET", PAGE)[1].decode()
    assert submit(server, "/advice/foods/stop", {"food_id": food.id}, page=PAGE)[0] == 303
    assert active_foods(store.database) == []


def test_food_table_shows_source_host_only(gui):
    server, _, _ = gui
    url = "https://www.example.com/ja/" + "%E7%B7%8F" * 30 + "?a=1"
    fields = {"name": "長い名前のフード", "kcal": "388.4", "source_url": url}
    assert submit(server, PAGE, fields, page=PAGE)[0] == 303
    html = request(server, "GET", PAGE)[1].decode()
    assert f'href="{url}"' in html
    assert ">www.example.com</a>" in html
    assert f">{url}</a>" not in html


def test_food_manual_entry_errors_keep_input(gui):
    server, _, _ = gui
    status, body = submit(server, PAGE, {"name": "手入力フード", "kcal": "900"}, page=PAGE)
    assert status == 400
    html = body.decode()
    assert 'value="手入力フード"' in html
    assert "30〜700" in html


def test_food_lookup_hidden_when_judge_unavailable(gui, monkeypatch):
    def check(self):
        raise ValueError("codex loginでCodex CLIにログインしてください")

    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", check)
    server, _, _ = gui
    html = request(server, "GET", PAGE)[1].decode()
    assert "codex login" in html
    assert 'action="/advice/foods/lookup"' not in html


def test_food_lookup_hidden_when_no_judge_can_search(gui, monkeypatch):
    monkeypatch.setattr(
        "poop_detector.gui.advice_worker.configured_lookup_judge",
        lambda config_path, problem=None: None,
    )
    server, _, _ = gui
    html = request(server, "GET", PAGE)[1].decode()
    assert "どれもウェブ検索に対応していない" in html
    assert 'action="/advice/foods/lookup"' not in html


def test_food_lookup_shown_with_a_web_capable_fallback(gui, judge_ready, monkeypatch):
    """主の判定器が Antigravity でも、予備の Codex で探せるなら探す欄を出す。"""
    from poop_detector.video.codex_cli import CodexCliJudge

    monkeypatch.setattr(
        "poop_detector.gui.advice_worker.configured_lookup_judge",
        lambda config_path, problem=None: (CodexCliJudge(), "codex", None),
    )
    server, _, _ = gui
    html = request(server, "GET", PAGE)[1].decode()
    assert 'action="/advice/foods/lookup"' in html


def test_food_lookup_failure_is_shown_in_japanese(gui, judge_ready):
    server, store, _ = gui
    submit(server, "/advice/foods/lookup", {"name": "失敗フード"}, page=PAGE)
    with store.database.connect() as db:
        db.execute("UPDATE food_lookups SET status='failed', failure='timeout'")
    assert "時間切れ" in request(server, "GET", PAGE)[1].decode()


def test_advice_foods_requires_login(gui):
    server, _, _ = gui
    assert request(server, "GET", PAGE, auth=False)[0] == 403


def test_lookup_draft_text_is_escaped_and_unsafe_url_is_not_linked(gui, judge_ready):
    server, store, _ = gui
    hostile = "<script>\"&'"
    with store.database.connect() as db:
        db.execute(
            """INSERT INTO food_lookups (id, name, status, product_name, maker, kcal_dk,
            source_url, note, requested_at) VALUES ('x', 'n', 'done', ?, ?, 3850,
            'javascript:alert(1)', ?, '2026-11-21T00:00:00+00:00')""",
            (hostile, hostile, hostile),
        )
    html = request(server, "GET", PAGE)[1].decode()
    assert "&lt;script&gt;" in html
    assert "<script>" not in html
    assert "javascript:" not in html


def test_food_post_without_csrf_is_refused(gui):
    server, _, _ = gui
    body = urlencode({"name": "x", "kcal": "385"})
    assert request(server, "POST", PAGE, body, FORM)[0] == 403
    assert request(server, "POST", PAGE, urlencode({"csrf": "wrong"}), FORM)[0] == 403


def test_empty_lookup_name_keeps_form_and_returns_400(gui, judge_ready):
    server, _, _ = gui
    status, body = submit(server, "/advice/foods/lookup", {"name": "   "}, page=PAGE)
    assert status == 400
    assert 'action="/advice/foods/lookup"' in body.decode()


# --- 目安・プロフィール・相談 ---

ADVICE = "/advice"


def test_advice_page_shows_guide_from_records(gui):
    server, store, _ = gui
    setup_guide(server, store)
    html = request(server, "GET", ADVICE)[1].decode()
    assert "104 g" in html
    assert "35 g" in html
    assert "FEDIAFの成長期の式" in html
    assert "獣医師の指示があればそちらを優先してください" in html


def test_advice_page_guides_missing_inputs(gui):
    server, store, _ = gui
    setup_guide(server, store, birth=False)
    html = request(server, "GET", ADVICE)[1].decode()
    assert "生年月日を入れてください" in html
    assert "104 g" not in html


def test_inactive_profile_food_is_treated_as_none(gui):
    server, store, _ = gui
    setup_guide(server, store, food_active=False)
    html = request(server, "GET", ADVICE)[1].decode()
    assert "フードのカロリーが分からないので" in html
    assert "104 g" not in html


def test_profile_breed_fills_size_and_adult_weight(gui):
    from poop_detector.records.profile import load_profile

    server, store, _ = gui
    fields = {
        "breed": "チワワ",
        "size_class": "",
        "adult_grams": "",
        "neutered": "1",
        "food_id": "",
    }
    assert submit(server, "/advice/profile", fields, page=ADVICE)[0] == 303
    profile = load_profile(store.database)
    assert (profile.size_class, profile.adult_grams, profile.neutered) == ("toy", 2500, True)
    # 手で入れた値は表で上書きしない。
    fields = {**fields, "size_class": "medium", "adult_grams": "12000"}
    assert submit(server, "/advice/profile", fields, page=ADVICE)[0] == 303
    profile = load_profile(store.database)
    assert (profile.size_class, profile.adult_grams) == ("medium", 12000)


def test_profile_invalid_weight_returns_400(gui):
    server, _, _ = gui
    fields = {"breed": "", "size_class": "", "adult_grams": "abc", "neutered": "", "food_id": ""}
    status, body = submit(server, "/advice/profile", fields, page=ADVICE)
    assert status == 400
    assert 'name="adult_grams" inputmode="numeric" value="abc"' in body.decode()


def _wait_for(server, path, text):
    import time

    deadline = time.monotonic() + 10
    html = ""
    while time.monotonic() < deadline:
        html = request(server, "GET", path)[1].decode()
        if text in html:
            return html
        time.sleep(0.1)
    raise AssertionError(f"{text!r} が出ませんでした: {html[:300]}")


def _thread_id(store):
    from poop_detector.records.advice import threads

    return threads(store.database)[0].id


def test_question_round_trip(gui, judge_ready):
    server, store, _ = gui
    request(server, "GET", ADVICE)
    status, _ = submit(
        server, "/advice/threads", {"title": "量の相談", "question": "今の量でいい？"}, page=ADVICE
    )
    assert status == 303
    thread_id = _thread_id(store)
    page = f"/advice/thread?id={thread_id}"
    first = request(server, "GET", page)[1].decode()
    assert "今の量でいい？" in first
    html = _wait_for(server, page, "量は今のままで大丈夫です")
    assert "回答を作っています" not in html
    status, headers, body = exchange(server, "GET", f"/advice/status?thread={thread_id}")
    assert status == 200
    assert json.loads(body) == {"state": "done"}
    assert "no-store" in headers["Cache-Control"]


def test_waiting_text_and_form_hidden_while_pending(gui, judge_ready, monkeypatch):
    from poop_detector.records.advice import start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    thread_id = start_thread(
        store.database, title="待ち", question="q", user_id=first_user(store), basis="{}"
    )
    # 作業スレッドに取られないよう、処理中の状態に固定する。
    with store.database.connect() as db:
        db.execute("UPDATE advice_messages SET status='running' WHERE role='assistant'")
    html = request(server, "GET", f"/advice/thread?id={thread_id}")[1].decode()
    assert "回答を作っています" in html
    assert 'action="/advice/ask"' not in html
    assert "data-advice-status" in html


def test_second_question_refused_while_pending(gui, judge_ready):
    from poop_detector.records.advice import start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    thread_id = start_thread(
        store.database, title="待ち", question="q", user_id=first_user(store), basis="{}"
    )
    with store.database.connect() as db:
        db.execute("UPDATE advice_messages SET status='running' WHERE role='assistant'")
    status, body = submit(
        server,
        "/advice/ask",
        {"thread_id": thread_id, "question": "もう一つ"},
        page=f"/advice/thread?id={thread_id}",
    )
    assert status == 400
    assert "前の質問の回答を待っています" in body.decode()


def test_failed_answer_shows_reason_and_retry(gui, judge_ready):
    from poop_detector.records.advice import start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    thread_id = start_thread(
        store.database, title="失敗", question="q", user_id=first_user(store), basis="{}"
    )
    with store.database.connect() as db:
        db.execute("UPDATE advice_messages SET status='failed', failure='timeout' WHERE seq=2")
        message = db.execute("SELECT id FROM advice_messages WHERE seq=2").fetchone()[0]
    page = f"/advice/thread?id={thread_id}"
    html = request(server, "GET", page)[1].decode()
    assert "時間切れでした" in html
    assert "もう一度聞く" in html
    assert submit(server, "/advice/retry", {"message_id": message}, page=page)[0] == 303
    with store.database.connect() as db:
        status = db.execute("SELECT status FROM advice_messages WHERE id=?", (message,)).fetchone()
    assert status[0] in ("queued", "running", "done")


def test_delete_thread_permissions(gui, judge_ready):
    from poop_detector.records.advice import start_thread, threads

    server, store, _ = gui
    request(server, "GET", ADVICE)
    owner = first_user(store)
    thread_id = start_thread(store.database, title="消す", question="q", user_id=owner, basis="{}")
    member = login(server, role="member")
    page = f"/advice/thread?id={thread_id}"
    html = exchange(server, "GET", page, headers=member, auth=False)[2].decode()
    assert 'action="/advice/delete"' not in html
    page_html = exchange(server, "GET", ADVICE, headers=member, auth=False)[2].decode()
    token = re.search(r'name="csrf" value="([^"]+)"', page_html)[1]
    body = urlencode({"csrf": token, "thread_id": thread_id})
    sent = {**member, **FORM}
    assert exchange(server, "POST", "/advice/delete", body, sent, auth=False)[0] == 403
    assert len(threads(store.database)) == 1
    assert submit(server, "/advice/delete", {"thread_id": thread_id}, page=page)[0] == 303
    assert threads(store.database) == []


def test_advice_page_hides_form_when_judge_unavailable(gui, monkeypatch):
    def check(self):
        raise ValueError("codex loginでCodex CLIにログインしてください")

    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", check)
    server, _, _ = gui
    html = request(server, "GET", ADVICE)[1].decode()
    assert "codex login" in html
    assert 'action="/advice/threads"' not in html


def test_today_guide(gui):
    from poop_detector.gui.advice_page import TodayGuide, today_guide
    from poop_detector.timezones import local_today

    server, store, _ = gui
    assert today_guide(store.database, local_today()) is None
    setup_guide(server, store)
    assert today_guide(store.database, local_today()) == TodayGuide(104, False, "", "")


def test_advice_status_for_unknown_thread_is_404(gui):
    server, _, _ = gui
    assert request(server, "GET", "/advice/status?thread=nope")[0] == 404


def test_advice_js_is_served(gui):
    server, _, _ = gui
    assert request(server, "GET", "/assets/advice.js")[0] == 200


def test_retry_on_deleted_thread_is_refused(gui, judge_ready):
    from poop_detector.records.advice import delete_thread, start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    owner = first_user(store)
    thread_id = start_thread(
        store.database, title="消した", question="q", user_id=owner, basis="{}"
    )
    with store.database.connect() as db:
        db.execute("UPDATE advice_messages SET status='failed', failure='timeout' WHERE seq=2")
        message = db.execute("SELECT id FROM advice_messages WHERE seq=2").fetchone()[0]
    delete_thread(store.database, thread_id, user_id=owner, admin=True)
    status, body = submit(
        server, "/advice/retry", {"message_id": message, "thread_id": thread_id}, page=ADVICE
    )
    assert status == 400
    assert "やり直す回答が見つかりません" in body.decode()
    with store.database.connect() as db:
        row = db.execute("SELECT status FROM advice_messages WHERE id=?", (message,)).fetchone()
    assert row[0] == "failed"


def test_retry_error_renders_thread_page(gui, judge_ready):
    from poop_detector.records.advice import start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    thread_id = start_thread(
        store.database, title="残る", question="q", user_id=first_user(store), basis="{}"
    )
    with store.database.connect() as db:
        db.execute("UPDATE advice_messages SET status='running' WHERE seq=2")
        message = db.execute("SELECT id FROM advice_messages WHERE seq=2").fetchone()[0]
    status, body = submit(
        server,
        "/advice/retry",
        {"message_id": message, "thread_id": thread_id},
        page=f"/advice/thread?id={thread_id}",
    )
    assert status == 400
    assert "残る" in body.decode()


def test_waiting_position_text(tmp_path):
    from poop_detector.gui.advice_page import message_rows
    from poop_detector.records.advice import messages, start_thread
    from poop_detector.records.database import Database

    database = Database(tmp_path / "events.sqlite3")
    start_thread(database, title="先", question="q", user_id="u", basis="{}")
    later = start_thread(database, title="後", question="q", user_id="u", basis="{}")
    rows = message_rows(database, messages(database, later))
    assert "前に1件" in str(rows[-1]["status_text"])


def test_gain_text_never_shows_negative_zero():
    from datetime import date

    from poop_detector.gui.advice_page import gain_text
    from poop_detector.records.weights import Weight

    today = date(2026, 11, 21)
    rows = [Weight("a", date(2026, 11, 1), 3000, ""), Weight("b", date(2026, 11, 20), 2999, "")]
    assert gain_text(rows, today) == "±0 g/週"
    flat = [Weight("a", date(2026, 11, 1), 3000, ""), Weight("b", date(2026, 11, 20), 3000, "")]
    assert gain_text(flat, today) == "±0 g/週"


def test_resubmitting_a_new_thread_form_creates_one_thread(gui):
    from poop_detector.records.advice import threads

    server, store, _ = gui
    request(server, "GET", "/")
    fields = {"title": "二重", "question": "q", "request_key": "same-key"}
    first = submit(server, "/advice/threads", fields, page=ADVICE)
    second = submit(server, "/advice/threads", fields, page=ADVICE)
    assert first[0] == second[0] == 303
    assert len(threads(store.database)) == 1


def test_answer_markdown_is_rendered_but_question_stays_plain(gui, judge_ready):
    from poop_detector.records.advice import start_thread

    server, store, _ = gui
    request(server, "GET", ADVICE)
    thread_id = start_thread(
        store.database,
        title="書式",
        question="**質問の記号**はそのまま",
        user_id=first_user(store),
        basis="{}",
    )
    with store.database.connect() as db:
        db.execute(
            "UPDATE advice_messages SET status='done', body=? WHERE seq=2",
            ("## 量\n\n- **朝** 36 g\n\n[出典](https://maker.example/p)",),
        )
    html = request(server, "GET", f"/advice/thread?id={thread_id}")[1].decode()
    assert "<h2>量</h2>" in html
    assert "<li><strong>朝</strong> 36 g</li>" in html
    assert 'href="https://maker.example/p" rel="noopener noreferrer"' in html
    assert "**質問の記号**はそのまま" in html


def test_treat_budget_tracks_main_food_and_edits(gui):
    from poop_detector.records.care import entries, last_feeding
    from poop_detector.records.foods import save_food
    from poop_detector.records.profile import save_profile
    from poop_detector.records.weights import save_birth_date, save_weight, weights
    from poop_detector.timezones import local_today

    server, store, _ = gui
    setup_guide(server, store)
    today = local_today()
    (food,) = active_foods(store.database)
    save_food_id = food.id

    save_food(
        store.database,
        name=food.name,
        kcal_dk=3884,
        source_url="",
        user_id=first_user(store),
        food_id=save_food_id,
    )
    save_profile(
        store.database,
        breed="トイ・プードル",
        size_class="toy",
        adult_grams=2500,
        neutered="",
        food_id=save_food_id,
    )
    save_birth_date(store.database, (today - timedelta(days=100)).isoformat())
    save_weight(store.database, weights(store.database)[0].id, today, 1268, "")
    assert "主食だけなら" in request(server, "GET", ADVICE)[1].decode()
    at = f"{today}T00:00"

    def record(**fields):
        return submit(server, "/care", {"kind": "feeding", "at": at, **fields}, page="/care")

    form = request(server, "GET", "/care?treat=1")[1].decode()
    assert 'value="treat" selected' in form
    assert 'name="food" value=""' in form
    status, error_page = record(energy_kcal="abc", meal_type="treat")
    assert status == 400
    assert "カロリーは0.1 kcal単位の正の数で入力してください" in error_page.decode()
    assert 'name="energy_kcal" value="abc"' in error_page.decode()

    assert record(food=food.name, grams="20")[0] == 303
    assert record(food="おやつA", energy_kcal="10", meal_type="treat")[0] == 303
    last = last_feeding(store.database)
    assert (last.food, last.amount_dg) == (food.name, 200)
    treat = next(row for row in entries(store.database, today) if row.is_treat)
    assert treat.energy_dk == 100
    html = request(server, "GET", ADVICE)[1].decode()
    assert "主食の1日分の目安 54.5 g" in html
    assert "残りの主食の目安 34.5 g" in html
    assert "おやつ 10.0 kcal" in html
    edit_page = request(server, "GET", f"/care?day={today}&id={treat.id}")[1].decode()
    assert 'value="treat" selected' in edit_page
    assert 'name="energy_kcal" value="10"' in edit_page

    assert record(id=treat.id, food=food.name, grams="3", meal_type="treat")[0] == 303
    html = request(server, "GET", ADVICE)[1].decode()
    assert "残りの主食の目安 34.1 g" in html

    assert record(id=treat.id, food="不明なおやつ", meal_type="treat")[0] == 303
    html = request(server, "GET", ADVICE)[1].decode()
    assert "カロリー不明の記録が1件" in html
    assert "77.7 kcal" in html
    assert "残りの主食の目安" not in html

    assert record(id=treat.id, energy_kcal="25", meal_type="treat")[0] == 303
    html = request(server, "GET", ADVICE)[1].decode()
    assert "おやつが1日の目安の10%を超えています" in html
    assert "残りの主食の目安" not in html

    assert submit(server, "/care/delete", {"id": treat.id}, page="/care")[0] == 303
    html = request(server, "GET", ADVICE)[1].decode()
    assert "残りの主食の目安 37.1 g" in html


def test_unmatched_food_is_shown_and_renamed_in_bulk(gui):
    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.timezones import local_now

    server, store, _ = gui
    setup_guide(server, store)
    (food,) = active_foods(store.database)
    now = local_now()
    for _ in range(2):
        save_entry(store.database, CareEntry("", now, "feeding", "u", "", "パピ<b>", 200))
    html = request(server, "GET", ADVICE)[1].decode()
    assert "0 kcal（一部不明）" in html
    assert "パピ&lt;b&gt;（2件）" in html
    assert 'action="/advice/feedings/rename"' in html
    fields = {"name": "パピ<b>", "food_id": food.id}
    assert submit(server, "/advice/feedings/rename", fields, page=ADVICE)[0] == 303
    html = request(server, "GET", f"{ADVICE}?renamed=2&food={food.id}")[1].decode()
    assert "2件の記録の銘柄を「パピー」に直しました" in html
    assert "154 kcal" in html
    assert 'action="/advice/feedings/rename"' not in html


def test_rename_feedings_error_returns_400(gui):
    server, store, _ = gui
    setup_guide(server, store)
    fields = {"name": "ない", "food_id": "missing"}
    status, body = submit(server, "/advice/feedings/rename", fields, page=ADVICE)
    assert status == 400
    assert "直す先のフード" in body.decode()
