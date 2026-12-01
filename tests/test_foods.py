"""フードの台帳とカロリー探しの依頼を検証する。"""

import pytest

from poop_detector.errors import InvalidInputError
from poop_detector.records import foods
from poop_detector.records.care import CareEntry, delete_entry, entries, save_entry
from poop_detector.records.database import Database
from poop_detector.timezones import parse_local


@pytest.fixture
def database(tmp_path):
    return Database(tmp_path / "e.sqlite3")


def add(database, name="ふつう", kcal_dk=3850, **extra):
    return foods.save_food(
        database, name=name, kcal_dk=kcal_dk, source_url="", user_id="u", **extra
    )


def test_parse_kcal_range_and_step():
    assert foods.parse_kcal("385") == 3850
    assert foods.parse_kcal("385.5") == 3855
    assert foods.parse_kcal("385,5") == 3855
    for bad in ("29.9", "700.1", "385.55", "abc", "３８５", ""):
        with pytest.raises(InvalidInputError, match="30〜700 kcal/100g"):
            foods.parse_kcal(bad)


def test_parse_source_url_requires_https():
    assert foods.parse_source_url("") == ""
    assert foods.parse_source_url("https://example.com/a") == "https://example.com/a"
    assert foods.parse_source_url("https://a.example/" + "a" * 482) != ""
    assert len("https://a.example/" + "a" * 482) == 500
    for bad in (
        "https://",
        "https://u:p@h.example/",
        "http://x",
        "javascript:alert(1)",
        "https://a b",
        "https://a\n",
        "https://" + "a" * 500,
    ):
        with pytest.raises(InvalidInputError, match="httpsのURL"):
            foods.parse_source_url(bad)


def test_save_food_rejects_duplicate_name(database):
    first = add(database, " ふつう ")
    with pytest.raises(InvalidInputError, match="同じ名前のフード"):
        add(database, "ふつう")
    other = add(database, "べつ")
    with pytest.raises(InvalidInputError, match="同じ名前のフード"):
        add(database, "ふつう", food_id=other)
    assert foods.kcal_by_name(database) == {"ふつう": 3850, "べつ": 3850}
    add(database, "ふつう", 3900, food_id=first)
    assert foods.kcal_by_name(database)["ふつう"] == 3900


def test_save_food_validates_name_and_missing_id(database):
    with pytest.raises(InvalidInputError):
        add(database, "  ")
    with pytest.raises(InvalidInputError):
        add(database, "あ" * 81)
    with pytest.raises(InvalidInputError):
        add(database, food_id="missing")


def test_stopped_food_leaves_active_list(database):
    keep = add(database, "b")
    gone = add(database, "a")
    assert [f.name for f in foods.active_foods(database)] == ["a", "b"]
    foods.stop_food(database, gone)
    assert [f.id for f in foods.active_foods(database)] == [keep]
    assert foods.kcal_by_name(database) == {"b": 3850}
    with pytest.raises(InvalidInputError):
        foods.stop_food(database, "missing")


def test_profile_kcal_ignores_stopped_and_empty(database):
    food = add(database)
    assert foods.profile_kcal(database, food) == 3850
    assert foods.profile_kcal(database, None) is None
    assert foods.profile_kcal(database, "") is None
    assert foods.profile_kcal(database, "missing") is None
    foods.stop_food(database, food)
    assert foods.profile_kcal(database, food) is None


def test_request_lookup_reuses_pending_request_for_same_name(database):
    first = foods.request_lookup(database, "ドッグフード", "u")
    assert foods.request_lookup(database, "ドッグフード", "v") == first
    with database.connect() as db:
        db.execute("UPDATE food_lookups SET status='running' WHERE id=?", (first,))
    assert foods.request_lookup(database, "ドッグフード", "u") == first
    with database.connect() as db:
        db.execute("UPDATE food_lookups SET status='done' WHERE id=?", (first,))
    assert foods.request_lookup(database, "ドッグフード", "u") != first
    assert foods.request_lookup(database, "べつ", "u") not in (first,)


def test_recent_lookups_newest_first_with_limit(database):
    old = foods.request_lookup(database, "a", "u", now=parse_local("2026-11-20T09:00"))
    new = foods.request_lookup(database, "b", "u", now=parse_local("2026-11-21T09:00"))
    rows = foods.recent_lookups(database)
    assert [r.id for r in rows] == [new, old]
    assert rows[0].status == "queued"
    assert rows[0].kcal_dk is None
    assert rows[0].failure is None
    assert [r.id for r in foods.recent_lookups(database, limit=1)] == [new]


def test_unregistered_names_lists_feeding_foods_not_in_ledger(database):
    at = parse_local("2026-11-21T08:00")
    for food in ("古い", "ふつう", "新しい"):
        at = at.replace(hour=at.hour + 1)
        save_entry(database, CareEntry("", at, "feeding", "u", "", food, 100))
    add(database, "ふつう")
    assert foods.unregistered_names(database) == ["新しい", "古い"]


def feed(database, at, food, amount_dg=100, **extra):
    return save_entry(
        database, CareEntry("", parse_local(at), "feeding", "u", "", food, amount_dg, **extra)
    )


def test_unmatched_feedings_lists_names_without_kcal(database):
    add(database, "ふつう")
    feed(database, "2026-11-21T08:00", "古い")
    feed(database, "2026-11-21T09:00", "古い")
    feed(database, "2026-11-21T10:00", "ふつう")
    feed(database, "2026-11-21T11:00", "新しい", is_treat=True)
    # カロリーを直接書いた記録・量のない記録・削除した記録は、名前を直しても変わらない。
    feed(database, "2026-11-21T12:00", "直接", energy_dk=500)
    feed(database, "2026-11-21T13:00", "量なし", amount_dg=None)
    gone = feed(database, "2026-11-21T14:00", "削除")
    delete_entry(database, gone)
    assert foods.unmatched_feedings(database) == [("新しい", 1), ("古い", 2)]


def test_rename_feedings_moves_records_to_registered_name(database):
    food = add(database, "ふつう")
    feed(database, "2026-11-21T08:00", "ふつ")
    feed(database, "2026-11-21T09:00", "ふつ", energy_dk=400)
    gone = feed(database, "2026-11-21T10:00", "ふつ")
    delete_entry(database, gone)
    assert foods.rename_feedings(database, "ふつ", food) == 2
    rows = entries(database, parse_local("2026-11-21T00:00").date())
    assert [row.food for row in rows] == ["ふつう", "ふつう"]
    assert foods.unmatched_feedings(database) == []
    with database.connect() as db:
        (deleted,) = db.execute("SELECT food FROM care_entries WHERE id=?", (gone,)).fetchone()
    assert deleted == "ふつ"


def test_rename_feedings_rejects_bad_input(database):
    food = add(database, "ふつう")
    stopped = add(database, "やめた")
    foods.stop_food(database, stopped)
    feed(database, "2026-11-21T08:00", "ふつ")
    for name, food_id in (("ふつ", "missing"), ("ふつ", stopped), ("", food), ("ない", food)):
        with pytest.raises(InvalidInputError):
            foods.rename_feedings(database, name, food_id)
    assert foods.unmatched_feedings(database) == [("ふつ", 1)]


def test_save_food_rejects_out_of_range_kcal_and_bad_url(database):
    with pytest.raises(InvalidInputError, match="30〜700 kcal/100g"):
        add(database, kcal_dk=10)
    with pytest.raises(InvalidInputError, match="httpsのURL"):
        foods.save_food(database, name="x", kcal_dk=3850, source_url="http://x", user_id="u")
    assert foods.active_foods(database) == []


def test_readding_stopped_name_reactivates_same_row(database):
    food = add(database)
    foods.stop_food(database, food)
    assert add(database, "ふつう", 4000) == food
    assert [(f.id, f.kcal_dk) for f in foods.active_foods(database)] == [(food, 4000)]
    assert foods.unregistered_names(database) == []
