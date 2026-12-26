"""フードの画面の、バーコードでの登録を検証する。"""

import base64
import json
from datetime import UTC, datetime

import numpy as np
import pytest
from support import ean13_photo, jpeg, request, submit

from poop_detector.features.advice.jobs import LookupResult, finish_lookup
from poop_detector.gui import asgi
from poop_detector.records.foods import active_foods, recent_lookups, save_food

PAGE = "/advice/foods"
READ = "/advice/foods/barcode/read"
CODE = "4901234567894"


@pytest.fixture
def judge_ready(monkeypatch):
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)


def read(server, image):
    status, body = submit(server, READ, {"image": base64.b64encode(image).decode()}, page=PAGE)
    return status, json.loads(body)


def finish(store, kcal_dk=3855, name="○○パピー 2kg"):
    with store.database.connect() as db:
        db.execute("UPDATE food_lookups SET status='running'")
    finish_lookup(
        store.database,
        recent_lookups(store.database)[0].id,
        LookupResult(name, "○○社", kcal_dk, "https://example.com/p", "確認の注記"),
        datetime.now(UTC),
    )


def open_code(server, code=CODE):
    status, body = request(server, "GET", f"{PAGE}?barcode={code}")
    return status, body.decode()


def test_photo_is_read_and_answers_the_code(gui):
    server, _, _ = gui
    status, data = read(server, jpeg(ean13_photo(CODE)))
    assert (status, data["code"]) == (200, CODE)


def test_unknown_photo_starts_the_lookup(gui, judge_ready):
    """写真で未登録のバーコードを読んだら、押さなくてもカロリー探しを頼む。"""
    server, store, _ = gui
    assert read(server, jpeg(ean13_photo(CODE))) == (200, {"code": CODE, "lookup": True})
    (lookup,) = recent_lookups(store.database)
    assert (lookup.barcode, lookup.status) == (CODE, "queued")
    html = open_code(server)[1]
    assert "AI が商品とカロリーを探しています" in html
    assert "data-lookup-pending" in html
    assert (
        'action="/advice/foods/lookup"'
        not in html.split('id="manual-food"')[0].split("カロリーを探す</h3>")[0]
    )
    # 読み直しても、同じ番号の依頼を重ねない。見つかった後も頼み直さない。
    assert read(server, jpeg(ean13_photo(CODE)))[1]["lookup"] is True
    finish(store)
    assert read(server, jpeg(ean13_photo(CODE)))[1] == {"code": CODE, "lookup": False}
    assert len(recent_lookups(store.database)) == 1
    html = open_code(server)[1]
    assert "探した結果は下の「カロリーを探す」にあります" in html
    assert "data-lookup-pending" not in html


def test_known_photo_or_unusable_judge_does_not_start_the_lookup(gui, monkeypatch):
    server, store, _ = gui
    monkeypatch.setattr(
        "poop_detector.gui.advice_worker.configured_lookup_judge",
        lambda config_path, problem=None: None,
    )
    assert read(server, jpeg(ean13_photo(CODE))) == (200, {"code": CODE, "lookup": False})
    food_id = save_food(store.database, name="ふつう", kcal_dk=3850, source_url="", user_id="u")
    submit(server, "/advice/foods/barcode/link", {"barcode": CODE, "food_id": food_id}, page=PAGE)
    # 登録済みの番号は、判定器を確かめる前に頼まないと決まる。
    assert read(server, jpeg(ean13_photo(CODE))) == (200, {"code": CODE, "lookup": False})
    assert recent_lookups(store.database) == []


def test_photo_larger_than_other_forms_is_accepted(gui):
    server, _, _ = gui
    photo = ean13_photo(CODE, module=6)
    noise = np.random.default_rng(1).integers(0, 40, photo.shape, np.uint8)
    image = jpeg(np.where(photo > 128, 255 - noise, noise).astype(np.uint8))
    assert len(image) > asgi.MAX_FORM_BYTES
    assert read(server, image)[1]["code"] == CODE


def test_unreadable_photo_explains_what_to_do(gui):
    server, _, _ = gui
    status, data = read(server, jpeg(np.full((300, 300), 255, np.uint8)))
    assert status == 422
    assert "番号を入力" in data["error"]
    assert read(server, b"not an image")[0] == 400
    assert submit(server, READ, {"image": "***"}, page=PAGE)[0] == 400


def test_reading_needs_login_and_csrf(gui):
    server, _, _ = gui
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert request(server, "POST", READ, "image=x", form, auth=False)[0] == 403
    assert request(server, "POST", READ, "image=x", form)[0] == 403


def test_only_the_photo_route_accepts_large_forms(gui):
    server, store, _ = gui
    fields = {"name": "a", "kcal": "385", "pad": "x" * asgi.MAX_FORM_BYTES}
    assert submit(server, PAGE, fields, page=PAGE)[0] == 400
    assert active_foods(store.database) == []


def test_unknown_barcode_is_looked_up_then_registered(gui, judge_ready):
    server, store, _ = gui
    status, html = open_code(server)
    assert status == 200
    assert "まだ登録されていません" in html
    assert submit(server, "/advice/foods/lookup", {"barcode": CODE}, page=PAGE)[0] == 303
    (lookup,) = recent_lookups(store.database)
    assert (lookup.name, lookup.barcode) == ("", CODE)
    finish(store)
    html = request(server, "GET", PAGE)[1].decode()
    assert 'value="○○パピー 2kg"' in html
    fields = {"name": "○○パピー", "kcal": "385.5", "source_url": "", "barcode": CODE}
    assert submit(server, PAGE, fields, page=PAGE)[0] == 303
    assert active_foods(store.database)[0].barcodes == (CODE,)
    html = open_code(server)[1]
    assert "「○○パピー」として登録済みです" in html


def test_product_without_calories_keeps_the_name_for_manual_entry(gui, judge_ready):
    server, store, _ = gui
    submit(server, "/advice/foods/lookup", {"barcode": CODE}, page=PAGE)
    finish(store, kcal_dk=None)
    html = request(server, "GET", PAGE)[1].decode()
    assert "カロリーは見つかりませんでした" in html
    assert "確認の注記" in html
    assert 'value="○○パピー 2kg"' in html


def test_long_product_name_fits_the_food_name(gui, judge_ready):
    server, store, _ = gui
    submit(server, "/advice/foods/lookup", {"barcode": CODE}, page=PAGE)
    finish(store, name="名" * 150)
    assert f'value="{"名" * 80}"' in request(server, "GET", PAGE)[1].decode()


def test_barcode_can_be_added_to_and_removed_from_a_food(gui):
    server, store, _ = gui
    food_id = save_food(store.database, name="ふつう", kcal_dk=3850, source_url="", user_id="u")
    assert 'action="/advice/foods/barcode/link"' in open_code(server)[1]
    link = {"barcode": CODE, "food_id": food_id}
    assert submit(server, "/advice/foods/barcode/link", link, page=PAGE)[0] == 303
    assert active_foods(store.database)[0].barcodes == (CODE,)
    remove = {"barcode": CODE}
    assert submit(server, "/advice/foods/barcode/unlink", remove, page=PAGE)[0] == 303
    assert active_foods(store.database)[0].barcodes == ()
    assert submit(server, "/advice/foods/barcode/unlink", remove, page=PAGE)[0] == 400
    missing = {"barcode": CODE, "food_id": "missing"}
    assert submit(server, "/advice/foods/barcode/link", missing, page=PAGE)[0] == 400


def test_mistyped_barcode_is_explained_and_kept(gui):
    server, _, _ = gui
    status, html = open_code(server, "4901234567890")
    assert status == 400
    assert "バーコードの番号" in html
    assert 'value="4901234567890"' in html


def test_failed_registration_keeps_the_barcode(gui):
    server, _, _ = gui
    fields = {"name": "a", "kcal": "900", "barcode": CODE}
    status, body = submit(server, PAGE, fields, page=PAGE)
    assert status == 400
    assert f'name="barcode" value="{CODE}"' in body.decode()


def test_barcode_script_is_served(gui):
    server, _, _ = gui
    assert "barcode.js" in request(server, "GET", PAGE)[1].decode()
    assert request(server, "GET", "/assets/barcode.js")[0] == 200
