"""フードの切り替え中の、混ぜた給餌の記録と目安を検証する。"""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from support import first_user, request, setup_guide, submit

from poop_detector.errors import InvalidInputError
from poop_detector.features.advice.context import build_context, current_mix
from poop_detector.features.advice.prompts import answer_prompt
from poop_detector.records.care import (
    CareEntry,
    entries,
    feeding_history,
    feeding_totals,
    last_feeding,
    quick_entry,
    save_entry,
)
from poop_detector.records.database import Database
from poop_detector.records.feeding_advice import intake_summary
from poop_detector.records.foods import (
    active_foods,
    rename_feedings,
    save_food,
    stop_food,
    unmatched_feedings,
)
from poop_detector.records.profile import FoodSwitch, load_profile, save_profile
from poop_detector.timezones import local_today, parse_local

DAY = date(2026, 11, 21)


@pytest.fixture
def database(tmp_path):
    return Database(tmp_path / "e.sqlite3")


def mixed(**extra):
    values = {
        "food": "旧",
        "amount_dg": 450,
        "mix_food": "新",
        "mix_amount_dg": 150,
        **extra,
    }
    return CareEntry("", parse_local("2026-11-21T08:00"), "feeding", "母", "", **values)


def add_food(database, name, kcal_dk):
    return save_food(database, name=name, kcal_dk=kcal_dk, source_url="", user_id="u")


def profile_fields(**extra):
    return {
        "breed": "",
        "size_class": "small",
        "adult_grams": 5000,
        "neutered": "",
        "food_id": "",
        **extra,
    }


# --- 記録 ---


def test_mixed_meal_is_saved_and_repeated(database):
    save_entry(database, mixed())
    last = last_feeding(database)
    assert (last.food, last.amount_dg, last.mix_food, last.mix_amount_dg) == ("旧", 450, "新", 150)
    assert last.total_dg == 600
    assert last.meal_text == "旧 45 g ＋ 新 15 g"
    assert set(feeding_history(database)[2]) == {"旧", "新"}
    assert feeding_totals(database, DAY, DAY) == {DAY: {"旧": 450, "新": 150}}

    identifier = quick_entry(database, "feeding", "父")
    again = next(row for row in entries(database, local_today()) if row.id == identifier)
    assert again.meal_text == last.meal_text
    assert again.actor == "父"

    save_entry(database, replace(again, mix_food="", mix_amount_dg=None))
    assert last_feeding(database).meal_text == "旧 ／ 45 g"


@pytest.mark.parametrize(
    "extra",
    [
        {"mix_food": ""},
        {"mix_amount_dg": None},
        {"food": ""},
        {"amount_dg": None},
    ],
)
def test_mixed_meal_needs_both_names_and_amounts(database, extra):
    with pytest.raises(InvalidInputError, match="両方の銘柄と量"):
        save_entry(database, mixed(**extra))


def test_treat_cannot_be_mixed(database):
    with pytest.raises(InvalidInputError, match="おやつ"):
        save_entry(database, mixed(is_treat=True))


def test_intake_adds_both_foods(database):
    def day(rates, **extra):
        return intake_summary([mixed(**extra)], rates, [DAY])[0]

    known = day({"旧": 4000, "新": 3000})
    assert (known.grams, known.main_kcal, known.unknown_count) == (60, 225, 0)
    partial = day({"旧": 4000})
    assert (partial.known_kcal, partial.kcal, partial.unknown_count) == (180, None, 1)
    direct = day({}, energy_dk=2000)
    assert (direct.main_kcal, direct.unknown_count) == (200, 0)


def test_mixed_food_names_can_be_matched_to_registered_foods(database):
    save_entry(database, mixed())
    add_food(database, "旧", 4000)
    new_id = add_food(database, "新フード", 3000)
    assert unmatched_feedings(database) == [("新", 1)]
    assert rename_feedings(database, "新", new_id) == 1
    assert unmatched_feedings(database) == []
    assert last_feeding(database).mix_food == "新フード"


# --- 切り替えの予定 ---


def test_share_rises_in_steps():
    switch = FoodSwitch("new", DAY, 7)
    shares = [switch.percent_on(DAY + timedelta(days=offset)) for offset in range(-1, 8)]
    assert shares == [0, 25, 25, 25, 50, 50, 75, 75, 100]


def test_profile_keeps_switch_until_finished(database):
    old, new = add_food(database, "旧", 4000), add_food(database, "新", 3000)
    save_profile(
        database,
        **profile_fields(
            food_id=old, switch_food_id=new, switch_start="2026-11-21", switch_days="7"
        ),
    )
    profile = load_profile(database)
    assert profile.switch == FoodSwitch(new, DAY, 7)
    assert profile.on(DAY + timedelta(days=6)) == profile
    done = profile.on(DAY + timedelta(days=7))
    assert (done.food_id, done.switch) == (new, None)
    save_profile(database, **profile_fields(food_id=old))
    assert load_profile(database).switch is None


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"food_id": ""}, "いまのフード"),
        ({"switch_food_id": "old"}, "別のフード"),
        ({"switch_food_id": "missing"}, "見つかりません"),
        ({"switch_start": "x"}, "始める日"),
        ({"switch_days": "2"}, "日数"),
        ({"switch_days": "61"}, "日数"),
        ({"switch_days": "７"}, "日数"),
    ],
)
def test_switch_input_errors(database, extra, message):
    old, new = add_food(database, "旧", 4000), add_food(database, "新", 3000)
    fields = profile_fields(
        food_id=old, switch_food_id=new, switch_start="2026-11-21", switch_days="7"
    )
    fields.update(extra)
    if fields["switch_food_id"] == "old":
        fields["switch_food_id"] = old
    with pytest.raises(InvalidInputError, match=message):
        save_profile(database, **fields)


# --- 画面 ---


def start_switch(server, store, *, days_ago=0, kcal_dk=3000):
    """setup_guide のフード（パピー 385 kcal）から、新しいフードへの切り替えを始める。"""
    setup_guide(server, store)
    old = active_foods(store.database)[0].id
    new = save_food(
        store.database,
        name="アダルト",
        kcal_dk=kcal_dk,
        source_url="",
        user_id=first_user(store),
    )
    fields = {
        "breed": "",
        "size_class": "small",
        "adult_grams": "5000",
        "neutered": "",
        "food_id": old,
        "switch_food_id": new,
        "switch_start": (local_today() - timedelta(days=days_ago)).isoformat(),
        "switch_days": "7",
    }
    assert submit(server, "/advice/profile", fields, page="/advice")[0] == 303
    return old, new


def html(server, path):
    status, body = request(server, "GET", path)
    assert status == 200
    return body.decode()


def test_advice_splits_the_daily_amount(gui):
    server, store, _ = gui
    start_switch(server, store)
    # 必要量 401 kcal ÷（385×75% + 300×25%）kcal/100g
    mix = current_mix(store.database, local_today())
    assert (mix.old_name, mix.new_name, mix.percent) == ("パピー", "アダルト", 25)
    assert mix.split(100) == (75, 25)
    page = html(server, "/advice")
    assert "切り替え中" in page
    assert "1日目／7日" in page
    assert "110 g" in page
    assert "パピー 82 g ＋ アダルト 28 g" in page
    assert 'name="switch_days" value="7"' in page
    assert "パピー 82 g ＋ アダルト 28 g" in html(server, "/")


def test_finished_switch_uses_only_the_new_food(gui):
    server, store, _ = gui
    _, new = start_switch(server, store, days_ago=7)
    assert current_mix(store.database, local_today()) is None
    page = html(server, "/advice")
    assert "フード：アダルト 300 kcal/100g" in page
    assert f'<option value="{new}" selected>' in page
    assert "1日目" not in page


def test_future_switch_still_uses_the_old_food(gui):
    server, store, _ = gui
    start_switch(server, store, days_ago=-2)
    page = html(server, "/advice")
    assert "104 g" in page
    assert "から切り替えます" in page
    assert " ＋ " not in page


def test_stopped_food_hides_the_split(gui):
    server, store, _ = gui
    _, new = start_switch(server, store)
    stop_food(store.database, new)
    page = html(server, "/advice")
    assert "量（g）は出せません" in page
    assert " ＋ " not in page


def test_profile_error_keeps_switch_fields(gui):
    server, store, _ = gui
    old, new = start_switch(server, store)
    fields = {
        "food_id": old,
        "switch_food_id": new,
        "switch_start": "2026-11-21",
        "switch_days": "99",
    }
    status, body = submit(server, "/advice/profile", fields, page="/advice")
    assert status == 400
    assert 'name="switch_days" value="99"' in body.decode()


def test_care_form_records_todays_mix(gui):
    server, store, _ = gui
    start_switch(server, store)
    assert "/care?suggest=1#feeding" in html(server, "/care")
    page = html(server, "/care?suggest=1")
    for value in (
        'name="food" value="パピー"',
        'name="grams" value="28"',
        'name="mix_food" value="アダルト"',
        'name="mix_grams" value="9"',
    ):
        assert value in page
    fields = {
        "kind": "feeding",
        "at": f"{local_today()}T00:00",
        "food": "パピー",
        "grams": "28",
        "mix_food": "アダルト",
        "mix_grams": "9",
    }
    assert submit(server, "/care", fields, page="/care")[0] == 303
    (entry,) = entries(store.database, local_today())
    assert entry.meal_text == "パピー 28 g ＋ アダルト 9 g"
    page = html(server, f"/care?id={entry.id}")
    assert 'name="mix_grams" value="9"' in page
    assert "パピー 28 g ＋ アダルト 9 g" in page
    home = html(server, "/")
    assert "パピー 28 g ＋ アダルト 9 g" in home
    assert "37 g" in home
    # おやつの入力欄には、前回混ぜたフードを入れない。
    assert 'name="mix_food" value=""' in html(server, "/care?treat=1")


def test_care_error_keeps_mix_input(gui):
    server, _, _ = gui
    fields = {
        "kind": "feeding",
        "at": f"{local_today()}T00:00",
        "food": "旧",
        "grams": "28",
        "mix_food": "新",
        "mix_grams": "",
    }
    status, body = submit(server, "/care", fields, page="/care")
    assert status == 400
    assert "両方の銘柄と量" in body.decode()
    assert 'name="mix_food" value="新"' in body.decode()


def test_prompt_explains_the_switch(gui):
    server, store, _ = gui
    start_switch(server, store)
    text = answer_prompt(build_context(store.database, store, "もも", local_today()), [], "量は？")
    assert "フードの切り替え: パピー から アダルト へ（7日間の1日目）" in text
    assert "アダルト を重さで25%" in text
