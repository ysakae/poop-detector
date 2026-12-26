"""ごはんの目安・プロフィール・家族で共有する相談と、フードの登録の画面。"""

import base64
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from ..config import Config
from ..errors import InvalidInputError
from ..features.advice.context import basis_text
from ..records.advice import (
    ThreadPermissionError,
    ask,
    delete_thread,
    messages,
    retry,
    start_thread,
    thread,
    threads,
)
from ..records.barcodes import food_of, link_barcode, parse_barcode, unlink_barcode
from ..records.breeds import BREEDS, SIZE_CLASSES, SIZE_NAMES, find_breed
from ..records.foods import (
    Food,
    Lookup,
    active_foods,
    dismiss_lookup,
    needs_attention,
    parse_kcal,
    parse_source_url,
    recent_lookups,
    registered_keys,
    rename_feedings,
    request_lookup,
    save_food,
    stop_food,
    unmatched_feedings,
    unregistered_names,
)
from ..records.profile import DEFAULT_SWITCH_DAYS, PetProfile, save_profile
from ..records.weights import parse_grams
from ..timezones import local_today
from . import advice_worker
from .advice_page import (
    DISCLAIMER,
    budget_view,
    gain_text,
    guide_view,
    intake_view,
    message_rows,
    snapshot,
    switch_view,
    thread_rows,
)
from .barcode_image import PHOTO_ERROR, read_barcode
from .pages import Query
from .routes import Form, first, get, is_admin, post
from .templating import render_template

if TYPE_CHECKING:
    from .exchange import Exchange as Handler

FOODS = "/advice/foods"
# フードの画面で読むカロリー探しの件数（いまの一覧と「これまでに探した結果」を合わせて）。
HISTORY_LIMIT = 30
FAILURES = {
    "timeout": "時間切れ",
    "unsupported": "この判定器はウェブ検索に対応していません",
    "invalid_output": "結果を読み取れませんでした",
}
STATUSES = {
    "queued": "順番待ち",
    "running": "探しています",
    "done": "見つかりました",
    "failed": "失敗",
}


def format_kcal(kcal_dk: int) -> str:
    """0.1 kcal 単位の整数を、必要なときだけ小数1桁で表す。"""
    whole, tenth = divmod(kcal_dk, 10)
    return f"{whole}.{tenth}" if tenth else str(whole)


def _safe_url(url: str) -> str:
    """表示に使える https の URL だけを返す。ほかは空（リンクにしない）。"""
    try:
        return parse_source_url(url)
    except InvalidInputError:
        return ""


def _food(food: Food) -> dict[str, object]:
    source_url = _safe_url(food.source_url)
    return {
        "id": food.id,
        "name": food.name,
        "kcal": format_kcal(food.kcal_dk),
        "source_url": source_url,
        # 商品ページの URL は長いので、表にはドメインだけを出す。
        "source_host": urlsplit(source_url).hostname or "",
        "barcodes": food.barcodes,
    }


def _lookup(lookup: Lookup) -> dict[str, object]:
    done = lookup.status == "done"
    status = STATUSES.get(lookup.status, lookup.status)
    if done and lookup.kcal_dk is None:
        status = "カロリーは見つかりませんでした" if lookup.product_name else "見つかりませんでした"
    return {
        "id": lookup.id,
        "title": lookup.name or f"バーコード {lookup.barcode}",
        # バーコードで探したときは、見つかった商品名を登録名の下書きにする。
        "name": lookup.draft_name,
        "barcode": lookup.barcode,
        "status": lookup.status,
        "status_text": status,
        "done": done,
        # 商品が分かっていれば、カロリーだけを袋の表示から書き足して登録できる。
        "draft": lookup.has_draft,
        "dismissed": lookup.dismissed,
        "product_name": lookup.product_name,
        "maker": lookup.maker,
        "kcal": "" if lookup.kcal_dk is None else format_kcal(lookup.kcal_dk),
        "source_url": _safe_url(lookup.source_url),
        "note": lookup.note,
        "failure": FAILURES.get(lookup.failure or "", "探せませんでした") if lookup.failure else "",
    }


def _config(handler: "Handler") -> Config:
    path = handler.app.config_path
    return Config.load(path) if path is not None else Config()


def _consult_problem(handler: "Handler") -> str | None:
    """相談を使えない理由。使えるなら None。"""
    config = _config(handler)
    return handler.app.judge_readiness.problem(config.review_provider, config.review_model)


NO_WEB_JUDGE = (
    "いまの判定器と予備の判定器（review.fallback）は、どれもウェブ検索に対応していないため、"
    "カロリー探しは使えません。Codex CLI か Claude Code CLI を予備に足すと使えます。"
)


def _lookup_problem(handler: "Handler") -> str | None:
    """カロリー探しを使えない理由。使えるなら None。

    作業スレッドと同じく、主の判定器と予備の判定器から、ウェブ検索に対応するものを選ぶ
    （テストで差し替えられるよう、モジュールから引く）。
    """
    readiness = handler.app.judge_readiness
    choice = advice_worker.configured_lookup_judge(handler.app.config_path, readiness.problem)
    if choice is None:
        return NO_WEB_JUDGE
    _, provider, model = choice
    return readiness.problem(provider, model or "")


def _code_lookup(lookups: list[Lookup], code: str) -> Lookup | None:
    """このバーコードで頼んだ、いちばん新しいカロリー探し（失敗と「使わない」としたものは除く）。

    「使わない」とした番号を読み直したときは、探し直す。
    """
    return next(
        (
            item
            for item in lookups
            if item.barcode == code and item.status != "failed" and not item.dismissed
        ),
        None,
    )


def _start_lookup(handler: "Handler", code: str) -> bool:
    """未登録のバーコードのカロリー探しを頼む。頼んだか、すでに頼んであれば True。

    見つかった後は頼み直さない（結果は画面に残っている）。探せないときは頼まない。
    """
    database = handler.app.store.database
    if food_of(database, code) is not None:
        return False
    found = _code_lookup(recent_lookups(database), code)
    if found is not None:
        return found.status != "done"
    if _lookup_problem(handler) is not None:
        return False
    request_lookup(database, "", _user_id(handler), barcode=code)
    return True


def _render(
    handler: "Handler",
    *,
    error: str = "",
    fields: dict[str, str] | None = None,
    lookup_name: str = "",
    barcode: str = "",
) -> None:
    """フードの画面。barcode は、入力されたまま（誤りを含みうる）の番号。"""
    database = handler.app.store.database
    foods = active_foods(database)
    try:
        code = parse_barcode(barcode) if barcode else ""
    except InvalidInputError as problem:
        code = ""
        error = error or str(problem)
    owner = food_of(database, code) if code else None
    lookups = recent_lookups(database, HISTORY_LIMIT)
    code_lookup = _code_lookup(lookups, code) if code and owner is None else None
    codes, names = registered_keys(database)
    now = datetime.now(UTC)
    attention = [needs_attention(item, codes, names, now) for item in lookups]
    page = render_template(
        "advice_foods.html",
        title=handler.app.title,
        token=handler.csrf,
        foods=[_food(food) for food in foods],
        barcode=barcode,
        code=code,
        owner=next((_food(food) for food in foods if food.id == owner), None),
        lookups=[_lookup(item) for item, keep in zip(lookups, attention, strict=True) if keep],
        history=[_lookup(item) for item, keep in zip(lookups, attention, strict=True) if not keep],
        code_lookup=_lookup(code_lookup) if code_lookup is not None else None,
        names=unregistered_names(database),
        lookup_problem=_lookup_problem(handler),
        values=fields or {},
        lookup_name=lookup_name,
        error=error,
    )
    handler.respond(400 if error else 200, page)


def _user_id(handler: "Handler") -> str:
    return handler.user.id if handler.user is not None else ""


@get(FOODS)
def foods_page(handler: "Handler", query: Query) -> None:
    _render(handler, barcode=first(query, "barcode"))


@post("/advice/foods/barcode/read")
def read_barcode_photo(handler: "Handler", form: Form) -> None:
    """写真のバーコードの番号を JSON で返す（static/barcode.js が使う）。写真は保存しない。"""
    data: dict[str, object]
    try:
        code = read_barcode(base64.b64decode(form.fields.get("image", ""), validate=True))
    except ValueError as error:  # base64 の誤りと InvalidInputError
        message = str(error) if isinstance(error, InvalidInputError) else PHOTO_ERROR
        status, data = 400, {"error": message}
    else:
        if code is not None:
            # 写真で読んだ未登録の番号は、押さなくても AI に探させる。
            status, data = 200, {"code": code, "lookup": _start_lookup(handler, code)}
        else:
            status = 422
            data = {
                "error": "バーコードを読み取れませんでした。"
                "明るい場所で正面から大きく撮り直すか、下の欄に番号を入力してください。"
            }
    handler.respond(status, json.dumps(data), "application/json; charset=utf-8")


@post("/advice/foods/barcode/link")
def link_food_barcode(handler: "Handler", form: Form) -> None:
    """登録済みのフードに、容量違いなどのバーコードを足す。"""
    code = form.fields.get("barcode", "")
    try:
        link_barcode(handler.app.store.database, code, form.fields.get("food_id", ""))
    except InvalidInputError as error:
        _render(handler, error=str(error), barcode=code)
        return
    handler.redirect(f"{FOODS}?{urlencode({'barcode': code})}")


@post("/advice/foods/barcode/unlink")
def unlink_food_barcode(handler: "Handler", form: Form) -> None:
    code = form.fields.get("barcode", "")
    try:
        unlink_barcode(handler.app.store.database, code)
    except InvalidInputError as error:
        _render(handler, error=str(error), barcode=code)
        return
    handler.redirect(f"{FOODS}?{urlencode({'barcode': code})}")


@post("/advice/foods/lookup")
def lookup_food(handler: "Handler", form: Form) -> None:
    try:
        request_lookup(
            handler.app.store.database,
            form.fields.get("name", ""),
            _user_id(handler),
            barcode=form.fields.get("barcode", ""),
        )
    except InvalidInputError as error:
        _render(
            handler,
            error=str(error),
            lookup_name=form.fields.get("name", ""),
            barcode=form.fields.get("barcode", ""),
        )
        return
    handler.redirect(FOODS)


@post("/advice/foods/lookup/dismiss")
def dismiss_food_lookup(handler: "Handler", form: Form) -> None:
    """カロリー探しの結果を「使わない」として、フードの画面の履歴にしまう。"""
    if not dismiss_lookup(handler.app.store.database, form.fields.get("lookup_id", "")):
        handler.respond(404, "カロリー探しの結果が見つかりません")
        return
    handler.redirect(FOODS)


@post(FOODS)
def register_food(handler: "Handler", form: Form) -> None:
    values = form.fields
    try:
        save_food(
            handler.app.store.database,
            name=values.get("name", ""),
            kcal_dk=parse_kcal(values.get("kcal", "")),
            source_url=parse_source_url(values.get("source_url", "").strip()),
            user_id=_user_id(handler),
            food_id=values.get("food_id", ""),
            barcode=values.get("barcode", ""),
        )
    except InvalidInputError as error:
        _render(handler, error=str(error), fields=dict(values), barcode=values.get("barcode", ""))
        return
    handler.redirect(FOODS)


@post("/advice/foods/stop")
def stop_registered_food(handler: "Handler", form: Form) -> None:
    try:
        stop_food(handler.app.store.database, form.fields.get("food_id", ""))
    except InvalidInputError as error:
        _render(handler, error=str(error))
        return
    handler.redirect(FOODS)


# --- 目安・プロフィール・相談 ---

ADVICE = "/advice"
THREAD = "/advice/thread"
NEUTERED = (("1", "済み"), ("0", "まだ"), ("", "未入力"))


def _profile_values(profile: PetProfile) -> dict[str, str]:
    neutered = "" if profile.neutered is None else str(int(profile.neutered))
    return {
        "breed": profile.breed,
        "size_class": profile.size_class or "",
        "adult_grams": "" if profile.adult_grams is None else str(profile.adult_grams),
        "neutered": neutered,
        "food_id": profile.food_id or "",
        "switch_food_id": profile.switch.food_id if profile.switch else "",
        "switch_start": (profile.switch.start if profile.switch else local_today()).isoformat(),
        "switch_days": str(profile.switch.days if profile.switch else DEFAULT_SWITCH_DAYS),
    }


def _render_advice(
    handler: "Handler",
    *,
    error: str = "",
    status: int = 200,
    profile_fields: dict[str, str] | None = None,
    ask_fields: dict[str, str] | None = None,
    notice: str = "",
) -> None:
    database = handler.app.store.database
    today = local_today()
    current = snapshot(database, today)
    foods = active_foods(database)
    selected = next((food for food in foods if food.id == current.profile.food_id), None)
    food_text = (
        ""
        if selected is None or current.mix is not None
        else f"{selected.name} {format_kcal(selected.kcal_dk)} kcal/100g"
    )
    intake, average, today_intake = intake_view(database, today)
    page = render_template(
        "advice.html",
        title=handler.app.title,
        token=handler.csrf,
        guide=guide_view(current.advice.guide, food_text),
        switch=switch_view(current, today),
        warnings=list(current.advice.warnings),
        missing=list(current.advice.missing),
        disclaimer=DISCLAIMER,
        intake=intake,
        unmatched=[{"name": name, "count": count} for name, count in unmatched_feedings(database)],
        notice=notice,
        budget=budget_view(today_intake, current.advice.guide, current.mix),
        average=average,
        gain=gain_text(current.weights, today),
        threads=thread_rows(threads(database)),
        consult_problem=_consult_problem(handler),
        ask_values=ask_fields or {},
        request_key=(ask_fields or {}).get("request_key") or uuid4().hex,
        profile=profile_fields or _profile_values(current.profile),
        breeds=[breed.name for breed in BREEDS],
        sizes=[(size, SIZE_NAMES[size]) for size in SIZE_CLASSES],
        neutered_options=NEUTERED,
        foods=[
            {"id": food.id, "label": f"{food.name}（{format_kcal(food.kcal_dk)} kcal/100g）"}
            for food in foods
        ],
        error=error,
    )
    handler.respond(status, page)


def _render_thread(
    handler: "Handler", thread_id: str, *, error: str = "", status: int = 200, question: str = ""
) -> None:
    database = handler.app.store.database
    found = thread(database, thread_id)
    if found is None:
        handler.respond(404, "相談が見つかりません")
        return
    rows = message_rows(database, messages(database, thread_id))
    waiting = any(row["waiting"] for row in rows)
    owner = handler.user is not None and handler.user.id == found.created_by
    page = render_template(
        "advice_thread.html",
        title=handler.app.title,
        token=handler.csrf,
        thread=found,
        messages=rows,
        waiting=waiting,
        can_delete=is_admin(handler) or owner,
        consult_problem=_consult_problem(handler),
        question=question,
        disclaimer=DISCLAIMER,
        error=error,
    )
    handler.respond(status, page)


def _basis(handler: "Handler") -> str:
    return basis_text(snapshot(handler.app.store.database, local_today()).advice)


@get(ADVICE)
def advice_page(handler: "Handler", query: Query) -> None:
    renamed = first(query, "renamed")
    food = next(
        (
            food
            for food in active_foods(handler.app.store.database)
            if food.id == first(query, "food")
        ),
        None,
    )
    notice = (
        f"{renamed}件の記録の銘柄を「{food.name}」に直しました"
        if renamed.isdigit() and food is not None
        else ""
    )
    _render_advice(handler, notice=notice)


@post("/advice/feedings/rename")
def rename_feedings_route(handler: "Handler", form: Form) -> None:
    """登録と名前が違う給餌の記録を、選んだフードの名前にまとめて直す。"""
    food_id = form.fields.get("food_id", "")
    try:
        count = rename_feedings(handler.app.store.database, form.fields.get("name", ""), food_id)
    except InvalidInputError as error:
        _render_advice(handler, error=str(error), status=400)
        return
    handler.redirect(f"{ADVICE}?{urlencode({'renamed': count, 'food': food_id})}")


@post("/advice/profile")
def save_profile_route(handler: "Handler", form: Form) -> None:
    values = {
        name: form.fields.get(name, "").strip()
        for name in (
            "breed",
            "size_class",
            "adult_grams",
            "neutered",
            "food_id",
            "switch_food_id",
            "switch_start",
            "switch_days",
        )
    }
    breed = find_breed(values["breed"])
    if breed is not None and not values["size_class"] and not values["adult_grams"]:
        values = {
            **values,
            "size_class": breed.size_class,
            "adult_grams": str(breed.adult_grams),
        }
    try:
        save_profile(
            handler.app.store.database,
            breed=values["breed"],
            size_class=values["size_class"],
            adult_grams=parse_grams(values["adult_grams"], "g") if values["adult_grams"] else None,
            neutered=values["neutered"],
            food_id=values["food_id"],
            switch_food_id=values["switch_food_id"],
            switch_start=values["switch_start"],
            switch_days=values["switch_days"],
        )
    except InvalidInputError as error:
        _render_advice(handler, error=str(error), status=400, profile_fields=values)
        return
    handler.redirect(ADVICE)


@post("/advice/threads")
def start_thread_route(handler: "Handler", form: Form) -> None:
    try:
        thread_id = start_thread(
            handler.app.store.database,
            title=form.fields.get("title", ""),
            question=form.fields.get("question", ""),
            user_id=_user_id(handler),
            basis=_basis(handler),
            request_key=form.fields.get("request_key", "").strip()[:64] or None,
        )
    except InvalidInputError as error:
        _render_advice(handler, error=str(error), status=400, ask_fields=dict(form.fields))
        return
    handler.redirect(f"{THREAD}?id={thread_id}")


@get(THREAD)
def thread_page(handler: "Handler", query: Query) -> None:
    _render_thread(handler, first(query, "id"))


@post("/advice/ask")
def ask_route(handler: "Handler", form: Form) -> None:
    thread_id = form.fields.get("thread_id", "")
    question = form.fields.get("question", "")
    try:
        ask(
            handler.app.store.database,
            thread_id,
            question=question,
            user_id=_user_id(handler),
            basis=_basis(handler),
        )
    except InvalidInputError as error:
        _render_thread(handler, thread_id, error=str(error), status=400, question=question)
        return
    handler.redirect(f"{THREAD}?id={thread_id}")


@post("/advice/retry")
def retry_route(handler: "Handler", form: Form) -> None:
    database = handler.app.store.database
    message_id = form.fields.get("message_id", "")
    try:
        thread_id = retry(database, message_id)
    except InvalidInputError as error:
        thread_id = form.fields.get("thread_id", "")
        if thread(database, thread_id) is None:
            _render_advice(handler, error=str(error), status=400)
        else:
            _render_thread(handler, thread_id, error=str(error), status=400)
        return
    handler.redirect(f"{THREAD}?id={thread_id}")


@post("/advice/delete")
def delete_route(handler: "Handler", form: Form) -> None:
    thread_id = form.fields.get("thread_id", "")
    try:
        delete_thread(
            handler.app.store.database,
            thread_id,
            user_id=_user_id(handler),
            admin=is_admin(handler),
        )
    except ThreadPermissionError as error:
        _render_advice(handler, error=str(error), status=403)
        return
    except InvalidInputError as error:
        _render_advice(handler, error=str(error), status=400)
        return
    handler.redirect(ADVICE)


@get("/advice/status")
def advice_status(handler: "Handler", query: Query) -> None:
    """会話の最後の回答の状態を JSON で返す（static/advice.js が使う）。預けない。"""
    if handler.headers.get("Sec-Fetch-Site") == "cross-site":
        handler.respond(403, "アクセスできません")
        return
    found = thread(handler.app.store.database, first(query, "thread"))
    if found is None:
        handler.respond(404, json.dumps({"state": "missing"}), "application/json; charset=utf-8")
        return
    state = found.state or "done"
    handler.respond(
        200,
        json.dumps({"state": state}),
        "application/json; charset=utf-8",
        {"Cache-Control": "no-store"},
    )
