"""家族が測った犬の体重を登録し、推移を表示する。"""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from ..errors import InvalidInputError
from ..records.care import entries
from ..records.database import Database
from ..records.feeding_advice import DayIntake, daily_targets, intake_summary
from ..records.foods import kcal_by_name
from ..records.profile import load_profile
from ..records.weights import (
    Weight,
    birth_date,
    parse_day,
    parse_grams,
    save_birth_date,
    save_weight,
    weights,
)
from ..timezones import local_today
from .pages import Query
from .routes import Form, first, get, post
from .templating import render_template
from .weight_chart import weight_chart

if TYPE_CHECKING:
    from .exchange import Exchange as Handler

# グラフと表に出す期間（?days=）。値は日数で、None は全期間。1年分の毎日の摂取カロリーの棒と
# 全測定を並べると、画面が300KB を超えて遅かったので、既定は直近90日にする。
PERIODS: dict[str, int | None] = {"30": 30, "90": 90, "365": 365, "all": None}
PERIOD_TEXT = {"30": "30日間", "90": "90日間", "365": "1年間", "all": "すべて"}
DEFAULT_PERIOD = "90"


def shown_since(rows: list[Weight], today: date, period: str) -> date | None:
    """グラフと表に出す最初の日。全期間なら None。

    今日と最後の測定の早いほうからさかのぼる。しばらく測っていなくても空にしない。
    """
    days = PERIODS[period]
    if days is None or not rows:
        return None
    return min(today, rows[-1].day) - timedelta(days=days - 1)


def _intake(
    database: Database, rows: list[Weight], first_day: date, today: date
) -> tuple[tuple[DayIntake, ...], dict[date, float]]:
    """first_day から昨日までの日ごとの摂取カロリーと、その日の目安。今日は途中なので除く。

    目安は期間の前の測定も使って決めるので、rows には全期間の測定を渡す。
    """
    if not rows or first_day >= today:
        return (), {}
    days = [first_day + timedelta(days=offset) for offset in range((today - first_day).days)]
    summary = intake_summary(entries(database, days[0], days[-1]), kcal_by_name(database), days)
    return summary, daily_targets(load_profile(database), rows, days)


def _render(
    handler: "Handler",
    *,
    selected: str = "",
    error: str = "",
    fields: dict[str, str] | None = None,
    period: str = DEFAULT_PERIOD,
) -> None:
    db = handler.app.store.database
    rows = weights(db)
    birth = birth_date(db)
    # 訂正する測定は、期間の外でも全期間から探す。
    edit = next((row for row in rows if row.id == selected), None)
    today = local_today()
    since = shown_since(rows, today, period)
    shown = [row for row in rows if since is None or row.day >= since]
    values = (
        fields
        if fields is not None
        else {
            "id": edit.id if edit else "",
            "day": edit.day.isoformat() if edit else today.isoformat(),
            "value": str(edit.grams) if edit else "",
            "note": edit.note if edit else "",
            "unit": "g",
        }
    )
    latest = rows[-1] if rows else None
    page = render_template(
        "weights.html",
        title=handler.app.title,
        token=handler.csrf,
        today=today.isoformat(),
        birth=birth,
        rows=list(reversed(shown)),
        period=period,
        periods=list(PERIOD_TEXT.items()),
        values=values,
        error=error,
        latest=latest,
        age=(latest.day - birth).days // 7 if latest and birth and latest.day >= birth else None,
        change=latest.grams - rows[-2].grams if latest and len(rows) > 1 else None,
        chart=weight_chart(shown, *_intake(db, rows, shown[0].day, today) if shown else ((), {})),
    )
    handler.respond(400 if error else 200, page)


@get("/weight")
def weight_page(handler: "Handler", query: Query) -> None:
    requested = first(query, "days")
    period = requested if requested in PERIODS else DEFAULT_PERIOD
    _render(handler, selected=first(query, "id"), period=period)


@post("/weight")
def record_weight(handler: "Handler", form: Form) -> None:
    values = form.fields
    database = handler.app.store.database
    try:
        if values.get("action") == "profile":
            save_birth_date(database, values.get("birth", ""))
        else:
            save_weight(
                database,
                values.get("id", ""),
                parse_day(values.get("day", "")),
                parse_grams(values.get("value", ""), values.get("unit", "")),
                values.get("note", "").strip(),
            )
    except InvalidInputError as error:
        _render(
            handler,
            error=str(error),
            fields=dict(values) if values.get("action") != "profile" else None,
        )
        return
    handler.redirect("/weight")
