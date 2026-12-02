"""スマホからの体重入力と書き出しを検証する。"""

import re
from datetime import date

from support import request, submit

from poop_detector.records.weights import save_weight


def test_family_records_and_corrects_weight(gui):
    server, _, _ = gui
    assert request(server, "GET", "/weight", auth=False)[0] == 403
    assert request(server, "GET", "/weight")[0] == 200
    assert (
        submit(server, "/weight", {"action": "profile", "birth": "2024-01-01"}, page="/weight")[0]
        == 303
    )
    for day, value, unit in (("2024-03-01", "1500", "g"), ("2024-03-08", "1.85", "kg")):
        assert (
            submit(server, "/weight", {"day": day, "value": value, "unit": unit}, page="/weight")[0]
            == 303
        )
    _, page = request(server, "GET", "/weight")
    html = page.decode()
    assert "1,850 g" in html
    assert "+350 g" in html
    assert "9週" in html
    assert '<svg class="weight-chart"' in html
    # 最新の体重は大きな数字で、前回との差は色付きのラベルで示す。
    assert re.search(r'体重</span><strong class="stat-value">1,850<span class="stat-unit">g', html)
    assert re.search(r'<span class="chip chip-[a-z]+">前回比 \+350 g</span>', html)
    assert 'style="' not in html.split('<svg class="weight-chart"', 1)[1].split("</svg>", 1)[0]
    identifier = re.search(r'href="/weight\?id=([a-f0-9]+)"', html)[1]
    assert (
        submit(
            server,
            "/weight",
            {"id": identifier, "day": "2024-03-08", "value": "1855", "unit": "g"},
            page="/weight",
        )[0]
        == 303
    )
    assert "1,855 g" in request(server, "GET", "/weight")[1].decode()


def test_weight_invalid_and_export(gui):
    server, _, _ = gui
    assert (
        submit(
            server, "/weight", {"day": "2024-03-01", "value": "NaN", "unit": "kg"}, page="/weight"
        )[0]
        == 400
    )
    assert (
        submit(
            server,
            "/weight",
            {"day": "2024-03-01", "value": "1850", "unit": "g", "note": "健診"},
            page="/weight",
        )[0]
        == 303
    )
    period = {"from": "2024-03-01", "to": "2024-03-02"}
    status, data = submit(server, "/manage/export/weights.csv", period, page="/manage/export")
    assert status == 200
    assert "2024-03-01,1850,健診" in data.decode("utf-8-sig")
    status, data = request(server, "GET", "/manage/export/summary?from=2024-03-01&to=2024-03-02")
    assert status == 200
    html = data.decode()
    assert "健診" in html
    assert '<text class="weight-axis-unit"' in html
    assert re.search(r'<text class="weight-tick weight-date-tick"[^>]+>3/1</text>', html)


def test_weight_chart_has_scaled_axes_and_focusable_measurements(gui):
    server, store, _ = gui
    for day, grams in (("2024-12-28", 1500), ("2024-12-29", 1630), ("2025-01-06", 1850)):
        save_weight(store.database, "", date.fromisoformat(day), grams, "")

    status, data = request(server, "GET", "/weight")
    assert status == 200
    html = data.decode()
    assert re.search(r'<text class="weight-axis-unit"[^>]+>g</text>', html)
    assert re.findall(r'<text class="weight-tick weight-gram-tick"[^>]+>([^<]+)</text>', html) == [
        "2,000",
        "1,800",
        "1,600",
        "1,400",
    ]
    dates = re.findall(r'<text class="weight-tick weight-date-tick"[^>]+>([^<]+)</text>', html)
    assert dates == ["2024/12/28", "2024/12/31", "2025/1/3", "2025/1/6"]
    points = re.findall(
        r'<g class="weight-data-point" transform="translate\((\d+) \d+\)" tabindex="0" '
        r'role="img" aria-label="([^"]+)">',
        html,
    )
    assert [label for _, label in points] == [
        "2024-12-28 1,500 g",
        "2024-12-29 1,630 g",
        "2025-01-06 1,850 g",
    ]
    first, middle, last = (int(x) for x, _ in points)
    assert first < middle < last
    assert abs((middle - first) * 9 - (last - first)) <= 5
    assert html.count('class="weight-tooltip"') == 3
    assert request(server, "GET", "/assets/weight_chart.js")[0] == 200


def test_weight_chart_keeps_equal_measurements_on_the_same_level(gui):
    server, store, _ = gui
    for day in (date(2024, 3, 1), date(2024, 3, 2)):
        save_weight(store.database, "", day, 1, "")

    status, data = request(server, "GET", "/weight")
    assert status == 200
    html = data.decode()
    heights = re.findall(r'<g class="weight-data-point" transform="translate\(\d+ (\d+)\)"', html)
    assert len(heights) == 2
    assert heights[0] == heights[1]
    assert re.search(r'<text class="weight-tick weight-gram-tick"[^>]+>0</text>', html)


def test_weight_chart_shows_daily_intake_below(gui):
    from datetime import datetime, time, timedelta

    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.records.foods import save_food
    from poop_detector.records.profile import save_profile
    from poop_detector.records.weights import save_birth_date
    from poop_detector.timezones import local_now, local_today

    server, store, _ = gui
    database = store.database
    today = local_today()
    save_birth_date(database, (today - timedelta(days=150)).isoformat())
    save_profile(database, breed="", size_class="small", adult_grams=5000, neutered="", food_id="")
    save_food(database, name="パピー", kcal_dk=4000, source_url="", user_id="u")
    save_weight(database, "", today - timedelta(days=6), 3000, "")
    save_weight(database, "", today - timedelta(days=2), 3200, "")

    def feed(days_ago, food, amount_dg, **extra):
        # 深夜に実行しても、今日の記録が未来の時刻にならないようにする。
        at = min(
            datetime.combine(today - timedelta(days=days_ago), time(8)).astimezone(), local_now()
        )
        save_entry(database, CareEntry("", at, "feeding", "u", "", food, amount_dg, **extra))

    feed(5, "パピー", 600)  # 60 g → 240 kcal
    feed(5, "ジャーキー", None, is_treat=True, energy_dk=150)  # おやつ 15 kcal
    feed(3, "パピー", 500)  # 200 kcal
    feed(3, "不明なフード", 100)  # カロリー不明
    feed(0, "パピー", 900)  # 今日の分は数えない

    html = request(server, "GET", "/weight")[1].decode()
    svg = html.split('<svg class="weight-chart"', 1)[1].split("</svg>", 1)[0]
    assert 'class="intake-panel"' in svg
    labels = re.findall(r'<g class="weight-data-point intake-day"[^>]*aria-label="([^"]+)"', svg)
    first = (today - timedelta(days=5)).isoformat()
    second = (today - timedelta(days=3)).isoformat()
    assert len(labels) == 2
    assert labels[0].startswith(f"{first} 主食 240 kcal・おやつ 15 kcal・目安 ")
    assert labels[1].startswith(f"{second} 主食 200 kcal・おやつ 0 kcal・目安 ")
    assert labels[1].endswith("（一部不明）")
    assert svg.count('class="intake-main" x=') == 2
    assert svg.count('class="intake-treat" x="-') == 1
    assert svg.count('class="intake-unknown"') == 1
    assert '<polyline class="intake-target"' in svg
    assert re.search(r'<text class="weight-axis-unit"[^>]+>kcal</text>', svg)
    for legend in ("主食", "おやつ", "目安"):
        assert f">{legend}</text>" in svg
    # 体重の点は、カロリーの棒と同じ横軸に並ぶ。
    bar_x = [
        int(x)
        for x in re.findall(
            r'class="weight-data-point intake-day" transform="translate\((\d+) ', svg
        )
    ]
    point_x = [
        int(x) for x in re.findall(r'class="weight-data-point" transform="translate\((\d+) ', svg)
    ]
    assert point_x[0] < bar_x[0] < bar_x[1] < point_x[1]
    assert "今日の分は含めません" in html
    assert 'style="' not in svg


def test_weight_chart_without_feedings_has_no_intake_panel(gui):
    server, store, _ = gui
    save_weight(store.database, "", date(2024, 3, 1), 1500, "")
    html = request(server, "GET", "/weight")[1].decode()
    assert 'class="intake-panel"' not in html


def _long_history(database, today, days=400):
    """3日ごとの測定と毎日の給餌を days 日分入れる（1年あまり使ったときの量）。"""
    from datetime import datetime, time, timedelta

    from poop_detector.records.care import CareEntry, save_entry
    from poop_detector.records.foods import save_food

    save_food(database, name="フード", kcal_dk=4000, source_url="", user_id="u")
    for offset in range(days, 0, -1):
        day = today - timedelta(days=offset)
        if offset % 3 == 0:
            save_weight(database, "", day, 3000 + offset, "")
        at = datetime.combine(day, time(8)).astimezone()
        save_entry(database, CareEntry("", at, "feeding", "u", "", "フード", 600))


def _points(html):
    return re.findall(r'<g class="weight-data-point" transform', html)


def _bars(html):
    return re.findall(r'<g class="weight-data-point intake-day"', html)


def test_weight_chart_shows_the_chosen_period(gui):
    # 1年分の毎日の棒と全測定を並べると、画面が300KB を超えて遅かった。既定は直近90日。
    from poop_detector.timezones import local_today

    server, store, _ = gui
    today = local_today()
    _long_history(store.database, today)
    html = request(server, "GET", "/weight")[1].decode()
    # 期間は、最後の測定（3日前）からさかのぼる。
    assert len(_points(html)) == len([d for d in range(3, 401, 3) if d <= 3 + 89])
    assert len(_bars(html)) <= 90
    assert len(html) < 120_000
    # 表も同じ期間の測定だけを並べる。最新の体重と前回比は全期間から求める。
    assert html.count('href="/weight?id=') == len(_points(html))
    assert "前回比" in html
    for value, shown in (("30", 30), ("365", 365), ("all", 400), ("bogus", 90)):
        page = request(server, "GET", f"/weight?days={value}")[1].decode()
        expected = [d for d in range(3, 401, 3) if d <= 3 + shown - 1]
        assert len(_points(page)) == len(expected), value
    selector = re.search(r'<select name="days">(.*?)</select>', html, re.S)[1]
    assert re.findall(r'<option value="([^"]+)"', selector) == ["30", "90", "365", "all"]
    assert '<option value="90" selected>' in selector
    # 期間の外の測定も、訂正の画面で開ける。
    old = re.findall(
        r'href="/weight\?id=([a-f0-9]+)"', request(server, "GET", "/weight?days=all")[1].decode()
    )[-1]
    assert str(3000 + 399) in request(server, "GET", f"/weight?id={old}")[1].decode()


def test_weight_chart_reaches_back_to_the_last_measurement(gui):
    # しばらく測っていなくても、最後の測定から期間の分をさかのぼって見せる（空にしない）。
    server, store, _ = gui
    for day, grams in (("2024-01-05", 2000), ("2024-02-20", 2500), ("2024-03-01", 2600)):
        save_weight(store.database, "", date.fromisoformat(day), grams, "")
    html = request(server, "GET", "/weight?days=30")[1].decode()
    assert len(_points(html)) == 2
