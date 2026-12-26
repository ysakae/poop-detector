"""フードの画面のカロリー探しの結果を、用が済んだら履歴にしまうことを確かめる。"""

import re
from datetime import UTC, datetime, timedelta

import pytest
from support import request, submit

from poop_detector.records.barcodes import link_barcode
from poop_detector.records.foods import (
    Lookup,
    dismiss_lookup,
    needs_attention,
    recent_lookups,
    registered_keys,
    save_food,
)

PAGE = "/advice/foods"
NOW = datetime(2026, 12, 27, 3, 0, tzinfo=UTC)
CODE = "4901234567894"


def lookup(**values):
    base = {
        "id": "l",
        "name": "○○パピー",
        "status": "done",
        "product_name": "○○パピー 2kg",
        "maker": "○○社",
        "kcal_dk": 3855,
        "source_url": "",
        "note": "",
        "failure": None,
    }
    return Lookup(**{**base, **values})


def attention(item, codes=(), names=()):
    return needs_attention(item, set(codes), set(names), NOW)


@pytest.mark.parametrize("status", ["queued", "running"])
def test_lookups_in_progress_stay(status):
    assert attention(lookup(status=status, kcal_dk=None, product_name=""), names={"○○パピー"})


def test_unregistered_draft_stays():
    assert attention(lookup())


def test_registered_by_name_goes_to_history():
    assert not attention(lookup(), names={"○○パピー"})


def test_barcode_draft_registered_under_its_product_name_goes_to_history():
    item = lookup(name="", barcode=CODE)
    assert not attention(item, names={"○○パピー 2kg"})


def test_barcode_linked_to_a_food_goes_to_history():
    item = lookup(name="", barcode=CODE)
    assert not attention(item, codes={CODE}, names={"別の名前で登録"})


def test_dismissed_draft_goes_to_history():
    assert not attention(lookup(dismissed=True))


def test_failures_stay_for_a_day():
    fresh = lookup(status="failed", kcal_dk=None, failure="timeout", finished_at=NOW.isoformat())
    old = lookup(
        status="failed",
        kcal_dk=None,
        failure="timeout",
        finished_at=(NOW - timedelta(days=1, minutes=1)).isoformat(),
    )
    assert attention(fresh)
    assert not attention(old)


def test_not_found_stays_for_a_day():
    found_nothing = {"kcal_dk": None, "product_name": ""}
    fresh = lookup(**found_nothing, finished_at=(NOW - timedelta(hours=23)).isoformat())
    old = lookup(**found_nothing, finished_at=(NOW - timedelta(days=2)).isoformat())
    assert attention(fresh)
    assert not attention(old)


def add_lookup(database, lookup_id, *, status="done", name="○○パピー", barcode="", **values):
    columns = {
        "id": lookup_id,
        "name": name,
        "status": status,
        "product_name": values.get("product_name", "○○パピー 2kg"),
        "kcal_dk": values.get("kcal_dk", 3855),
        "requested_at": values.get("at", NOW.isoformat()),
        "finished_at": values.get("finished", datetime.now(UTC).isoformat()),
        "barcode": barcode,
        "failure": values.get("failure"),
    }
    marks = ", ".join("?" for _ in columns)
    with database.connect() as db:
        db.execute(
            f"INSERT INTO food_lookups ({', '.join(columns)}) VALUES ({marks})",  # noqa: S608
            tuple(columns.values()),
        )


def test_registered_keys_include_names_and_barcodes(tmp_path):
    from poop_detector.records.database import events_database

    database = events_database(tmp_path)
    food_id = save_food(database, name="○○パピー", kcal_dk=3855, source_url="", user_id="u")
    link_barcode(database, CODE, food_id)
    assert registered_keys(database) == ({CODE}, {"○○パピー"})


def test_only_finished_lookups_can_be_dismissed(tmp_path):
    from poop_detector.records.database import events_database

    database = events_database(tmp_path)
    add_lookup(database, "done")
    add_lookup(database, "running", status="running", name="探し中")
    assert dismiss_lookup(database, "done", NOW)
    assert not dismiss_lookup(database, "running", NOW)
    assert not dismiss_lookup(database, "missing", NOW)
    found = {item.id: item.dismissed for item in recent_lookups(database)}
    assert found == {"done": True, "running": False}


def sections(html):
    """（いまの一覧, 履歴）の HTML。"""
    start = html.find("<h3>カロリーを探す</h3>")
    end = html.find('id="manual-food"')
    part = html[start:end]
    history = part.find('id="lookup-history"')
    return (part, "") if history < 0 else (part[:history], part[history:])


def test_registered_lookup_moves_to_the_history(gui):
    server, store, _ = gui
    add_lookup(store.database, "a")
    active, history = sections(request(server, "GET", PAGE)[1].decode())
    assert 'id="lookup-a"' in active
    assert "この値で登録" in active
    fields = {"name": "○○パピー", "kcal": "385.5", "source_url": ""}
    assert submit(server, PAGE, fields, page=PAGE)[0] == 303
    active, history = sections(request(server, "GET", PAGE)[1].decode())
    assert 'id="lookup-a"' not in active
    assert 'id="lookup-a"' in history
    assert "これまでに探した結果（1件）" in history
    # 履歴には登録のフォームを出さない。
    assert "この値で登録" not in history


def test_dismiss_button_moves_a_draft_to_the_history(gui):
    server, store, _ = gui
    add_lookup(store.database, "b", name="使わないフード")
    active, _ = sections(request(server, "GET", PAGE)[1].decode())
    assert re.search(r'name="lookup_id" value="b"', active)
    assert "使わない</button>" in active
    status, _ = submit(server, "/advice/foods/lookup/dismiss", {"lookup_id": "b"}, page=PAGE)
    assert status == 303
    active, history = sections(request(server, "GET", PAGE)[1].decode())
    assert 'id="lookup-b"' not in active
    assert 'id="lookup-b"' in history
    assert "使わないことにしました" in history


def test_dismissing_a_lookup_in_progress_is_refused(gui):
    server, store, _ = gui
    add_lookup(store.database, "c", status="running", name="探し中")
    status, _ = submit(server, "/advice/foods/lookup/dismiss", {"lookup_id": "c"}, page=PAGE)
    assert status == 404
    active, history = sections(request(server, "GET", PAGE)[1].decode())
    assert 'id="lookup-c"' in active
    assert history == ""


def test_dismissed_barcode_can_be_looked_up_again(gui, monkeypatch):
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)
    server, store, _ = gui
    add_lookup(store.database, "d", name="", barcode=CODE)
    page = f"{PAGE}?barcode={CODE}"
    assert "結果を見る" in request(server, "GET", page)[1].decode()
    submit(server, "/advice/foods/lookup/dismiss", {"lookup_id": "d"}, page=PAGE)
    html = request(server, "GET", page)[1].decode()
    assert "結果を見る" not in html
    assert "商品を探す" in html
