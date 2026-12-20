"""不在の記録（犬がサークルにいなかった区間）と、「お留守番」「一緒にお出かけ」の切り替えの画面。"""

from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from ..records.absences import ABSENCE_LABELS, Absences, AwayMode
from ..records.away_periods import AwayPeriods
from ..records.outings import OutingActiveError, Outings
from ..web_push import WebPushNotifier, push_subject
from .list_time import list_time
from .pages import Query, record_filters
from .routes import Form, first, get, post
from .templating import render_template

if TYPE_CHECKING:
    from .accounts import User
    from .exchange import Exchange as Handler
    from .server import GuiApp

PRESENCE_PAGE = "/presence"


def _minutes(value: float | None) -> str:
    return "続いています" if value is None else f"約{round(value)}分"


@get(PRESENCE_PAGE)
def presence_page(handler: "Handler", query: Query) -> None:
    """不在の区間を新しい順に並べ、散歩などのラベルを付けられるようにする。"""
    database = handler.app.store.database
    rows = [
        {
            "id": row.id,
            "when": list_time(row.started_at.isoformat()),
            "length": _minutes(row.minutes),
            "away": row.away,
            "interrupted": row.interrupted,
            "label": ABSENCE_LABELS.get(row.label or ""),
        }
        for row in Absences(database).list()
    ]
    handler.respond(
        200,
        render_template(
            "presence.html",
            title=handler.app.title,
            token=handler.csrf,
            rows=rows,
            labels=ABSENCE_LABELS,
            away=AwayMode(database).since() is not None,
            saved=first(query, "saved") == "1",
            record_filters=record_filters(query),
        ),
    )


@post("/presence/label")
def label_absence(handler: "Handler", form: Form) -> None:
    identifier = form.fields.get("id", "")
    user = handler.user.name if handler.user is not None else ""
    try:
        Absences(handler.app.store.database).label(identifier, form.fields.get("label", ""), user)
    except (KeyError, ValueError):
        handler.respond(400, "不在の記録かラベルが正しくありません")
        return
    params = urlencode({"saved": "1", **record_filters(form.values)})
    handler.redirect(f"{PRESENCE_PAGE}?{params}#absence-{identifier}")


def notify_return(app: "GuiApp", user: "User | None", period_id: str) -> None:
    """在宅に戻したことを、押した人以外の家族に Web Push で知らせる（ntfy には送らない）。"""
    if user is None:
        return
    notifier = WebPushNotifier(
        app.push_subscriptions, app.push_keys, subject=push_subject(app.site.public_base or "")
    )
    notifier.send_return_home(user.name, period_id, exclude_user=user.id)


@post("/away")
def set_away(handler: "Handler", form: Form) -> None:
    """「お留守番」を切り替え、もとの画面へ戻す。"""
    away = form.fields.get("away")
    if away not in ("1", "0"):
        handler.respond(400, "お留守番中か在宅かを選んでください")
        return
    user = handler.user.name if handler.user is not None else ""
    database = handler.app.store.database
    returning = away == "0" and AwayMode(database).since() is not None
    try:
        AwayMode(database).set_away(away == "1", user)
    except OutingActiveError:
        handler.respond(400, "一緒にお出かけ中です。帰宅してからお留守番を始めてください")
        return
    finished = AwayPeriods(database).latest_finished() if returning else None
    if finished is not None:
        notify_return(handler.app, handler.user, finished.id)
    if form.fields.get("back") == PRESENCE_PAGE:
        params = urlencode(record_filters(form.values))
        handler.redirect(f"{PRESENCE_PAGE}?{params}" if params else PRESENCE_PAGE)
    else:
        handler.redirect("/")


@post("/outing")
def set_outing(handler: "Handler", form: Form) -> None:
    """「一緒にお出かけ」を始めるか終え、ホームへ戻す。帰宅予定日（return）は任意。"""
    outing = form.fields.get("outing")
    planned = form.fields.get("return", "").strip()
    if outing not in ("1", "0"):
        handler.respond(400, "お出かけを始めるか、帰宅したかを選んでください")
        return
    try:
        planned_return = date.fromisoformat(planned) if planned else None
    except ValueError:
        handler.respond(400, "帰宅予定日の形式が正しくありません")
        return
    user = handler.user.name if handler.user is not None else ""
    outings = Outings(handler.app.store.database)
    if outing == "1":
        outings.start(user, planned_return)
    else:
        outings.end(user)
    handler.redirect("/")
