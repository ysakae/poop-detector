"""ごはんの目安と相談の画面に出す値を整える。"""

from dataclasses import dataclass
from datetime import date, timedelta
from math import floor

from ..features.advice.context import Mix, current_advice, current_mix
from ..features.advice.jobs import waiting_position
from ..records.advice import Message, Thread
from ..records.breeds import SIZE_NAMES
from ..records.care import entries
from ..records.database import Database
from ..records.feeding_advice import Advice, DayIntake, Guide, intake_summary, weekly_gain
from ..records.foods import kcal_by_name
from ..records.profile import PetProfile, load_profile
from ..records.weights import Weight, weights
from ..timezones import to_local
from .markdown_text import answer_html

INTAKE_DAYS = 7
TREAT_SHARE = 0.10
DISCLAIMER = "目安です。獣医師の指示があればそちらを優先してください。"
STATE_NAMES = {"queued": "回答待ち", "running": "回答待ち", "done": "回答済み", "failed": "失敗"}
ANSWER_FAILURES = {
    "timeout": "時間切れでした",
    "rate_limited": "混み合っていました",
}
DEFAULT_FAILURE = "回答を作れませんでした"
WORKING = "回答を作っています"


@dataclass(frozen=True)
class Snapshot:
    """画面を作る時点の、プロフィール・体重・目安と、フードの切り替え中の混ぜ方。"""

    profile: PetProfile
    weights: list[Weight]
    advice: Advice
    mix: Mix | None


def snapshot(database: Database, today: date) -> Snapshot:
    """記録から目安を計算する。止めたフードのカロリーは使わない。"""
    profile = load_profile(database).on(today)
    rows = weights(database)
    return Snapshot(
        profile, rows, current_advice(database, today, rows), current_mix(database, today)
    )


@dataclass(frozen=True)
class TodayGuide:
    """ホームに出す今日の目安。mix と meal_mix は、切り替え中の1日分と1回分の内訳。"""

    grams: int
    warned: bool
    mix: str
    meal_mix: str


def today_guide(database: Database, today: date) -> TodayGuide | None:
    """今日の1日の量の目安（g、1 g 単位）。出せないときは None。"""
    current = snapshot(database, today)
    guide = current.advice.guide
    if guide is None or guide.grams_per_day is None:
        return None
    meal = suggested_meal(current)
    return TodayGuide(
        round(guide.grams_per_day),
        bool(current.advice.warnings),
        current.mix.text(guide.grams_per_day) if current.mix else "",
        current.mix.text(sum(meal)) if current.mix and meal else "",
    )


def suggested_meal(current: Snapshot) -> tuple[int, int] | None:
    """切り替え中の1回分の（いまのフード, 新しいフード）の g。決められないときは None。"""
    guide = current.advice.guide
    if current.mix is None or guide is None or guide.grams_per_meal is None:
        return None
    old, new = current.mix.split(guide.grams_per_meal)
    return (old, new) if old and new else None


def switch_view(current: Snapshot, today: date) -> dict[str, object] | None:
    """フードの切り替えの説明。予定がないか、終わっていれば None。"""
    switch = current.profile.switch
    if switch is None:
        return None
    if today < switch.start:
        return {
            "text": f"{switch.start.month}/{switch.start.day} から切り替えます。",
            "day": "",
            "meal": "",
        }
    mix, guide = current.mix, current.advice.guide
    if mix is None:
        return None
    meal = suggested_meal(current)
    return {
        "text": (
            f"フードの切り替え中（{mix.day}日目／{mix.days}日）："
            f"今日は {mix.new_name} を重さで {mix.percent}% 混ぜます。"
        ),
        "day": mix.text(guide.grams_per_day) if guide and guide.grams_per_day is not None else "",
        "meal": mix.text(sum(meal)) if meal else "",
    }


def _headline(guide: Guide) -> str:
    parts = [
        f"{guide.months}か月・{guide.weight_grams / 1000:g} kg",
        f"{guide.weight_day.month}/{guide.weight_day.day} 測定",
        SIZE_NAMES[guide.size_class],
    ]
    if guide.adult_grams is not None:
        parts.append(f"成犬 約{guide.adult_grams / 1000:g} kg予想")
    return f"{parts[0]}（{'・'.join(parts[1:])}）"


def _meal_text(guide: Guide) -> str:
    if guide.grams_per_meal is None:
        return ""
    return f"（1回 {round(guide.grams_per_meal)} g × {guide.meals}回）"


def guide_view(guide: Guide | None, food_text: str) -> dict[str, object] | None:
    """目安の表示用の値。目安が出せないときは None。"""
    if guide is None:
        return None
    grams = guide.grams_per_day
    return {
        "headline": _headline(guide),
        "kcal": round(guide.kcal_per_day),
        "grams": None if grams is None else round(grams),
        "meal": _meal_text(guide),
        "food": food_text,
        "formula": (
            f"{guide.formula_label}・安静時 {guide.rer:.0f} kcal × 係数 {guide.factor:.3g}"
            + (f"（成犬の予想体重の {guide.ratio:.0%}）" if guide.ratio is not None else "")
        ),
    }


def intake_view(database: Database, today: date) -> tuple[list[dict[str, str]], str, DayIntake]:
    """直近7日の給餌の行と、記録のある日の平均の文。"""
    days = [today - timedelta(days=offset) for offset in range(INTAKE_DAYS - 1, -1, -1)]
    summary = intake_summary(entries(database, days[0], today), kcal_by_name(database), days)
    rows = [
        {
            "day": f"{item.day.month}/{item.day.day}",
            "grams": f"{item.grams:g} g",
            "kcal": f"{item.known_kcal:.0f} kcal" + ("（一部不明）" if item.kcal is None else ""),
        }
        for item in summary
    ]
    recorded = [item.grams for item in summary if item.grams > 0]
    average = f"記録のある日の平均 {sum(recorded) / len(recorded):.0f} g/日" if recorded else ""
    return rows, average, summary[-1]


def budget_view(
    intake: DayIntake, guide: Guide | None, mix: Mix | None = None
) -> dict[str, str | int | bool]:
    """今日の記録を表示し、確認できる場合に主食を何 g 足せるか示す。"""
    view: dict[str, str | int | bool] = {
        "main": f"{intake.main_kcal:.1f}",
        "treat": f"{intake.treat_kcal:.1f}",
        "total": f"{intake.known_kcal:.1f}",
        "unknown": intake.unknown_count,
        "over_limit": False,
    }
    if guide is None:
        return view
    target = guide.kcal_per_day
    limit = target * TREAT_SHARE
    over_limit = intake.treat_kcal - limit > 1e-9
    view.update(treat_limit=f"{floor(limit * 10) / 10:.1f}", over_limit=over_limit)
    if over_limit or intake.unknown_count or guide.grams_per_day is None:
        return view
    grams_per_kcal = guide.grams_per_day / target
    if intake.treat_kcal:
        view["adjusted"] = f"{(target - intake.treat_kcal) * grams_per_kcal:.1f}"
    remaining = max(0.0, target - intake.known_kcal) * grams_per_kcal
    view["remaining"] = f"{remaining:.1f}"
    if mix is not None and round(remaining):
        view["remaining_mix"] = mix.text(remaining)
    return view


def gain_text(rows: list[Weight], today: date) -> str:
    gain = weekly_gain(rows, today)
    if gain is None:
        return ""
    grams = round(gain)
    return f"{grams:+d} g/週" if grams else "±0 g/週"


def thread_rows(threads: list[Thread]) -> list[dict[str, str]]:
    return [
        {
            "id": item.id,
            "title": item.title,
            "updated": to_local(item.updated_at.isoformat()).strftime("%m/%d"),
            "author": item.author_name,
            "state": STATE_NAMES.get(item.state, ""),
        }
        for item in threads
    ]


def failure_text(kind: str | None) -> str:
    return ANSWER_FAILURES.get(kind or "", DEFAULT_FAILURE)


def message_rows(database: Database, items: list[Message]) -> list[dict[str, object]]:
    """会話の画面の1件ずつ。回答待ちの文と失敗の文もここで決める。"""
    rows: list[dict[str, object]] = []
    for item in items:
        waiting = item.role == "assistant" and item.status in ("queued", "running")
        status_text = ""
        if waiting:
            ahead = waiting_position(database, item.id) if item.status == "queued" else 0
            status_text = (
                f"混み合っているので順番を待っています（前に{ahead}件）" if ahead else WORKING
            )
        rows.append(
            {
                "id": item.id,
                "name": "AI" if item.role == "assistant" else item.author_name,
                "assistant": item.role == "assistant",
                "time": to_local(item.created_at.isoformat()).strftime("%m/%d %H:%M"),
                "body": item.body,
                # AI の回答だけを Markdown として出す。家族が書いた質問と、
                # 変換すると大きすぎる回答（answer_html が None）は文字のまま。
                "html": answer_html(item.body) if item.role == "assistant" else None,
                "waiting": waiting,
                "status_text": status_text,
                "failed": item.status == "failed",
                "failure": failure_text(item.failure) if item.status == "failed" else "",
            }
        )
    return rows
