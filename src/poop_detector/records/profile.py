"""犬のプロフィール（生年月日・犬種・体格・去勢・フード）の読み書き。"""

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date

from ..errors import InvalidInputError
from .breeds import SIZE_CLASSES, SizeClass
from .database import Database

MAX_BREED_LENGTH = 60
DEFAULT_SWITCH_DAYS = 7
MIN_SWITCH_DAYS = 3
MAX_SWITCH_DAYS = 60


@dataclass(frozen=True)
class FoodSwitch:
    """フードの切り替えの予定。days 日かけて、新しいフードの割合を3段階で増やす。"""

    food_id: str
    start: date
    days: int

    def percent_on(self, day: date) -> int:
        """その日の新しいフードの割合（重さの%）。始める前は0、終わったら100。"""
        elapsed = (day - self.start).days
        if elapsed < 0:
            return 0
        if elapsed >= self.days:
            return 100
        return 25 * (elapsed * 3 // self.days + 1)


@dataclass(frozen=True)
class PetProfile:
    """保存済みのプロフィール。未入力の項目は空（None か空文字）。"""

    birth: date | None
    breed: str
    size_class: SizeClass | None
    adult_grams: int | None
    neutered: bool | None
    food_id: str | None
    switch: FoodSwitch | None = None

    def on(self, day: date) -> "PetProfile":
        """その日に切り替えが終わっていれば、新しいフードを「いまのフード」にして返す。"""
        if self.switch is None or self.switch.percent_on(day) < 100:
            return self
        return replace(self, food_id=self.switch.food_id, switch=None)


def _size(value: object) -> SizeClass | None:
    return next((size for size in SIZE_CLASSES if size == value), None)


def load_profile(database: Database) -> PetProfile:
    with database.connect() as db:
        row = db.execute(
            "SELECT birth, breed, size_class, adult_grams, neutered, food_id, "
            "switch_food_id, switch_start, switch_days FROM pet_profile WHERE id = 1"
        ).fetchone()
    if row is None:
        return PetProfile(None, "", None, None, None, None)
    return PetProfile(
        birth=date.fromisoformat(row["birth"]) if row["birth"] else None,
        breed=row["breed"] or "",
        size_class=_size(row["size_class"]),
        adult_grams=row["adult_grams"],
        neutered=None if row["neutered"] is None else bool(row["neutered"]),
        food_id=row["food_id"] or None,
        switch=(
            FoodSwitch(
                row["switch_food_id"], date.fromisoformat(row["switch_start"]), row["switch_days"]
            )
            if row["switch_food_id"]
            else None
        ),
    )


def _parse_switch(food_id: str, switch_food_id: str, start: str, days: str) -> FoodSwitch | None:
    """切り替えの予定の入力を確かめる。切り替え先が空なら、日付と日数は見ない。"""
    if not switch_food_id:
        return None
    if not food_id:
        raise InvalidInputError("切り替えるときは、いまのフードも選んでください")
    if switch_food_id == food_id:
        raise InvalidInputError("切り替え先には、いまのフードとは別のフードを選んでください")
    try:
        first = date.fromisoformat(start)
    except ValueError:
        raise InvalidInputError("切り替えを始める日を入力してください") from None
    if not re.fullmatch(r"[0-9]{1,2}", days) or not MIN_SWITCH_DAYS <= int(days) <= MAX_SWITCH_DAYS:
        raise InvalidInputError(
            f"切り替えの日数は{MIN_SWITCH_DAYS}〜{MAX_SWITCH_DAYS}日で入力してください"
        )
    return FoodSwitch(switch_food_id, first, int(days))


def save_profile(
    database: Database,
    *,
    breed: str,
    size_class: str,
    adult_grams: int | None,
    neutered: str,
    food_id: str,
    switch_food_id: str = "",
    switch_start: str = "",
    switch_days: str = "",
) -> None:
    """生年月日以外の項目を保存する。行がなければ作る。切り替え先が空なら予定を消す。"""
    name = breed.strip()
    if len(name) > MAX_BREED_LENGTH or any(unicodedata.category(char) == "Cc" for char in breed):
        raise InvalidInputError("犬種は60文字以内で入力してください")
    if size_class and size_class not in SIZE_CLASSES:
        raise InvalidInputError("体格を選んでください")
    if neutered not in ("1", "0", ""):
        raise InvalidInputError("去勢・避妊の有無を選んでください")
    switch = _parse_switch(food_id, switch_food_id, switch_start, switch_days)
    with database.connect() as db:
        for chosen in (food_id, switch_food_id):
            if (
                chosen
                and not db.execute(
                    "SELECT 1 FROM foods WHERE id = ? AND active = 1", (chosen,)
                ).fetchone()
            ):
                raise InvalidInputError("選んだフードが見つかりません")
        db.execute(
            "INSERT INTO pet_profile (id, breed, size_class, adult_grams, neutered, food_id, "
            "switch_food_id, switch_start, switch_days) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "breed=excluded.breed, size_class=excluded.size_class, "
            "adult_grams=excluded.adult_grams, neutered=excluded.neutered, "
            "food_id=excluded.food_id, switch_food_id=excluded.switch_food_id, "
            "switch_start=excluded.switch_start, switch_days=excluded.switch_days",
            (
                name or None,
                size_class or None,
                adult_grams,
                int(neutered) if neutered else None,
                food_id or None,
                switch.food_id if switch else None,
                switch.start.isoformat() if switch else None,
                switch.days if switch else None,
            ),
        )
