"""相談の指示文に入れる、犬の状況（目安・体重・給餌・排泄・フード）を集める。"""

import json
from dataclasses import dataclass
from datetime import date, timedelta

from ...records.care import entries, feeding_totals
from ...records.database import Database
from ...records.events import Store
from ...records.feeding_advice import (
    Advice,
    DayIntake,
    compute_advice,
    intake_summary,
    weekly_gain,
)
from ...records.feeding_plans import plans_for_day
from ...records.foods import Food, active_foods, kcal_by_name, profile_kcal
from ...records.profile import PetProfile, load_profile
from ...records.weights import Weight, weights
from ...timezones import to_local

WEIGHT_DAYS = 90
MAX_WEIGHT_POINTS = 30
RECENT_DAYS = 14


@dataclass(frozen=True)
class Mix:
    """フードの切り替え中の、その日の混ぜ方。percent は新しいフードの重さの割合。"""

    old_name: str
    new_name: str
    percent: int
    # 切り替えの何日目か（1から）と、全体の日数。
    day: int
    days: int
    # 混ぜたフード 100 g あたりのカロリー（0.1 kcal単位）。
    kcal_dk: int

    def split(self, grams: float) -> tuple[int, int]:
        """量を、いまのフードと新しいフードの g に分ける。足すと元の量（1 g 単位）になる。"""
        total = round(grams)
        new = round(total * self.percent / 100)
        return total - new, new

    def text(self, grams: float) -> str:
        old, new = self.split(grams)
        return f"{self.old_name} {old} g ＋ {self.new_name} {new} g"


@dataclass(frozen=True)
class AdviceContext:
    """指示文の材料。excretions は（日付、排便の数、排尿の数）。"""

    pet_name: str
    profile: PetProfile
    advice: Advice
    weights: tuple[Weight, ...]
    intake: tuple[DayIntake, ...]
    meals: int
    excretions: tuple[tuple[date, int, int], ...]
    foods: tuple[Food, ...]
    # 間引く前の全体重から求めた直近28日の伸び（g/週）。画面と同じ値。
    weekly_gain_g: float | None = None
    # 日ごとのフード名と量（g）。intake と同じ並び。
    intake_foods: tuple[tuple[tuple[str, float], ...], ...] = ()
    # フードを切り替えている途中なら、今日の混ぜ方。
    mix: Mix | None = None


def _thin(rows: list[Weight]) -> tuple[Weight, ...]:
    """多いときは等間隔に間引く。最初と最新は残す。"""
    if len(rows) <= MAX_WEIGHT_POINTS:
        return tuple(rows)
    last = len(rows) - 1
    steps = MAX_WEIGHT_POINTS - 1
    return tuple(rows[round(i * last / steps)] for i in range(MAX_WEIGHT_POINTS))


def _excretions(store: Store, days: list[date]) -> tuple[tuple[date, int, int], ...]:
    feces = dict.fromkeys(days, 0)
    urine = dict.fromkeys(days, 0)
    for row in store.records_between(days[0], days[-1]) if days else ():
        day = to_local(row["actual_start"] or row["timestamp"]).date()
        if day not in feces:
            continue
        kind = row["excretion_type"]
        if kind in ("feces", "both"):
            feces[day] += 1
        if kind in ("urine", "both"):
            urine[day] += 1
    return tuple((day, feces[day], urine[day]) for day in days)


def current_mix(database: Database, today: date) -> Mix | None:
    """切り替えている途中の、今日の混ぜ方。途中でないか、どちらかのフードを止めていれば None。"""
    profile = load_profile(database)
    switch = profile.switch
    if switch is None:
        return None
    percent = switch.percent_on(today)
    foods = {food.id: food for food in active_foods(database)}
    old, new = foods.get(profile.food_id or ""), foods.get(switch.food_id)
    if not 0 < percent < 100 or old is None or new is None:
        return None
    return Mix(
        old_name=old.name,
        new_name=new.name,
        percent=percent,
        day=(today - switch.start).days + 1,
        days=switch.days,
        kcal_dk=round((old.kcal_dk * (100 - percent) + new.kcal_dk * percent) / 100),
    )


def _today_kcal(database: Database, profile: PetProfile, today: date) -> int | None:
    """今日与える主食のカロリー。切り替えている途中は混ぜたカロリーで、分からなければ None。"""
    current = profile.on(today)
    if current.switch is not None and current.switch.percent_on(today) > 0:
        mix = current_mix(database, today)
        return mix.kcal_dk if mix else None
    return profile_kcal(database, current.food_id)


def current_advice(database: Database, today: date, rows: list[Weight] | None = None) -> Advice:
    """画面と相談で共通の目安。体重は全記録の最後の1件を使う（期間で切らない）。"""
    profile = load_profile(database)
    latest = rows if rows is not None else weights(database)
    return compute_advice(
        profile,
        latest[-1] if latest else None,
        _today_kcal(database, profile, today),
        len(plans_for_day(database, today)),
        today,
    )


def build_context(database: Database, store: Store, pet_name: str, today: date) -> AdviceContext:
    """直近の記録から相談の材料を作る。体重は90日、給餌と排泄は14日分。"""
    profile = load_profile(database)
    rows = weights(database, today - timedelta(days=WEIGHT_DAYS - 1), today)
    meals = len(plans_for_day(database, today))
    advice = current_advice(database, today)
    days = [today - timedelta(days=offset) for offset in range(RECENT_DAYS - 1, -1, -1)]
    totals = feeding_totals(database, days[0], today)
    return AdviceContext(
        pet_name=pet_name,
        profile=profile,
        advice=advice,
        weights=_thin(rows),
        intake=intake_summary(entries(database, days[0], today), kcal_by_name(database), days),
        meals=meals,
        excretions=_excretions(store, days),
        foods=tuple(active_foods(database)),
        weekly_gain_g=weekly_gain(rows, today),
        intake_foods=tuple(
            tuple(sorted((name, dg / 10) for name, dg in totals.get(day, {}).items()))
            for day in days
        ),
        mix=current_mix(database, today),
    )


def basis_text(advice: Advice) -> str:
    """質問を送った時点の目安の要約（短い JSON）。目安が出せないときは空のオブジェクト。"""
    guide = advice.guide
    if guide is None:
        return "{}"
    grams = guide.grams_per_day
    return json.dumps(
        {
            "months": guide.months,
            "weight_grams": guide.weight_grams,
            "kcal_per_day": round(guide.kcal_per_day),
            "grams_per_day": None if grams is None else round(grams),
        },
        ensure_ascii=False,
    )
