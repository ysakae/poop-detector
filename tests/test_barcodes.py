"""バーコード（JAN）の確かめ方、台帳への結び付け、写真からの読み取りを検証する。"""

import cv2
import numpy as np
import pytest
from support import ean13_photo, jpeg

from poop_detector.errors import InvalidInputError
from poop_detector.gui import barcode_image
from poop_detector.gui.barcode_image import read_barcode
from poop_detector.records import barcodes, foods
from poop_detector.records.database import Database

CODE = "4901234567894"
OTHER = "4512345678906"


@pytest.fixture
def database(tmp_path):
    return Database(tmp_path / "e.sqlite3")


def add(database, name="ふつう", **extra):
    return foods.save_food(database, name=name, kcal_dk=3850, source_url="", user_id="u", **extra)


def test_parse_barcode_accepts_jan_and_upc():
    assert barcodes.parse_barcode(" 4901234567894 ") == CODE
    assert barcodes.parse_barcode("4901-2345 67894") == CODE
    assert barcodes.parse_barcode("４９０１２３４５６７８９４") == CODE
    assert barcodes.parse_barcode("49123456") == "49123456"
    # 米国の UPC-A は、先頭に 0 を足した13桁と同じ商品を指す。
    assert barcodes.parse_barcode("036000291452") == "0036000291452"


def test_parse_barcode_rejects_wrong_digits():
    for bad in ("", "4901234567890", "490123456789", "abc", "4901234567894x", "0" * 13):
        with pytest.raises(InvalidInputError, match="バーコード"):
            barcodes.parse_barcode(bad)


def test_food_is_saved_with_its_barcode(database):
    food_id = add(database, barcode=CODE)
    assert barcodes.food_of(database, CODE) == food_id
    assert barcodes.food_of(database, OTHER) is None
    assert foods.active_foods(database)[0].barcodes == (CODE,)


def test_one_food_can_have_barcodes_of_several_sizes(database):
    food_id = add(database, barcode=CODE)
    barcodes.link_barcode(database, OTHER, food_id)
    barcodes.link_barcode(database, OTHER, food_id)  # 同じ結び付けは何度でもよい
    assert foods.active_foods(database)[0].barcodes == (OTHER, CODE)


def test_barcode_of_another_food_is_refused_and_nothing_is_saved(database):
    add(database, barcode=CODE)
    with pytest.raises(InvalidInputError, match="「ふつう」に登録済み"):
        add(database, "べつ", barcode=CODE)
    assert [food.name for food in foods.active_foods(database)] == ["ふつう"]
    other = add(database, "べつ")
    with pytest.raises(InvalidInputError, match="「ふつう」に登録済み"):
        barcodes.link_barcode(database, CODE, other)


def test_barcode_of_stopped_food_can_move(database):
    stopped = add(database, barcode=CODE)
    foods.stop_food(database, stopped)
    assert barcodes.food_of(database, CODE) is None
    moved = add(database, "べつ", barcode=CODE)
    assert barcodes.food_of(database, CODE) == moved


def test_link_needs_active_food_and_unlink_removes(database):
    with pytest.raises(InvalidInputError, match="フードを選んで"):
        barcodes.link_barcode(database, CODE, "missing")
    add(database, barcode=CODE)
    barcodes.unlink_barcode(database, CODE)
    assert barcodes.food_of(database, CODE) is None
    with pytest.raises(InvalidInputError):
        barcodes.unlink_barcode(database, CODE)


@pytest.mark.parametrize("code", [CODE, OTHER])
@pytest.mark.parametrize("module", [2, 3, 6, 10])
@pytest.mark.parametrize("angle", [0, 12, 90, 180])
def test_read_barcode_from_photo(code, module, angle):
    assert read_barcode(jpeg(ean13_photo(code, module=module, angle=angle))) == code


def test_photo_without_barcode_is_none():
    noise = np.random.default_rng(1).integers(0, 255, (600, 800), np.uint8)
    assert read_barcode(jpeg(noise)) is None
    assert read_barcode(jpeg(np.full((600, 800), 255, np.uint8))) is None


def test_broken_or_huge_photo_is_refused(monkeypatch):
    png = cv2.imencode(".png", np.zeros((20, 20), np.uint8))[1].tobytes()
    for bad in (b"", b"abc", b"\xff\xd8\xff", b"\xff\xd8\xff\xe0\x00\x00", png):
        with pytest.raises(InvalidInputError, match="写真を読み取れません"):
            read_barcode(bad)
    # 復号の前に大きさを確かめるので、小さなファイルが大量のメモリーを使うことはない。
    monkeypatch.setattr(barcode_image, "MAX_SIDE", 100)
    with pytest.raises(InvalidInputError, match="写真を読み取れません"):
        read_barcode(jpeg(np.zeros((20, 200), np.uint8)))
