"""押したことがすぐ分かる表示（送信中のボタンと、画面の移動中の帯）を検証する。"""

import re
from collections import defaultdict
from pathlib import Path

import pytest
from jinja2 import Environment, meta
from support import exchange, login

from poop_detector.gui.assets import asset_url

STATIC = Path(__file__).resolve().parents[1] / "src" / "poop_detector" / "gui" / "static"
TEMPLATES = STATIC.parent / "templates"

# 行頭から始まる宣言。関数やブロックの中の宣言は字下げしているので当たらない。
TOP_LEVEL = re.compile(
    r"^(?:const|let|var|class|(?:async\s+)?function\b\s*\*?)\s*([\w$]+)", re.MULTILINE
)


def page_scripts(template):
    """テンプレートと、その継承元・取り込み先が読み込むスクリプトの名前を集める。"""
    environment = Environment(autoescape=True)
    scripts, seen, waiting = set(), set(), [template]
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        source = (TEMPLATES / name).read_text("utf-8")
        scripts.update(re.findall(r"asset\('([\w.]+\.js)'\)", source))
        waiting.extend(filter(None, meta.find_referenced_templates(environment.parse(source))))
    return scripts


def page(server, path, cookie):
    status, _, body = exchange(server, "GET", path, headers=cookie, auth=False)
    assert status == 200, path
    return body.decode()


def test_every_signed_in_page_loads_the_busy_script(gui):
    server, _, _ = gui
    cookie = login(server)
    for path in ("/", "/records", "/manage", "/manage/models"):
        tag = f'<script src="{asset_url("busy.js")}" defer></script>'
        assert tag in page(server, path, cookie)
    status, headers, _ = exchange(server, "GET", "/assets/busy.js")
    assert status == 200
    assert headers["Content-Type"].startswith("text/javascript")


def test_script_leaves_handled_submits_and_clicks_alone():
    script = (STATIC / "busy.js").read_text("utf-8")
    # ほかのスクリプトが自分で処理した送信やクリックには、表示を出さない。
    assert script.count("defaultPrevented") >= 2
    # 戻るボタンで画面が戻ったときは、表示を消す。
    assert "pageshow" in script
    # ダウンロードのように画面が変わらない送信は、印を付けて除く。
    assert "data-no-busy" in script
    # 送信の値が消えないよう、ボタンを止めるのは送信を始めたあと。
    assert "setTimeout" in script


def test_downloads_do_not_show_the_busy_state(gui):
    server, _, _ = gui
    html = page(server, "/manage/export", login(server))
    for action in ("/manage/export/records.csv", "/manage/export/backup"):
        form = re.search(rf'<form[^>]*action="{action}"[^>]*>', html)[0]
        assert "data-no-busy" in form


def test_slow_buttons_say_what_they_are_doing():
    html = (TEMPLATES / "models.html").read_text("utf-8")
    assert 'data-busy-label="CLI に問い合わせています…"' in html


def test_busy_styles_respect_reduced_motion():
    css = (TEMPLATES / "style.css").read_text("utf-8")
    assert ".page-busy" in css
    assert 'button[aria-busy="true"]' in css
    assert re.search(r"prefers-reduced-motion:\s*reduce\)[^}]*\.page-busy", css)


@pytest.mark.parametrize("template", sorted(path.name for path in TEMPLATES.glob("[!_]*.html")))
def test_scripts_on_the_same_page_do_not_share_top_level_names(template):
    # 通常のスクリプトはトップレベルの名前を共有する。const などが重なると、後から読むほうが
    # 「already been declared」で丸ごと動かない。
    owners = defaultdict(set)
    for script in page_scripts(template):
        for name in TOP_LEVEL.findall((STATIC / script).read_text("utf-8")):
            owners[name].add(script)
    assert {name: sorted(used) for name, used in owners.items() if len(used) > 1} == {}


def test_page_scripts_follow_the_shared_frame_and_partials():
    assert {"menu.js", "busy.js", "live.js", "clip_storage.js"} <= page_scripts("home.html")
    assert "bar" not in TOP_LEVEL.findall("    const bar = 1;")
    assert TOP_LEVEL.findall("const a = 1;\nasync function b() {}\nclass C {}") == ["a", "b", "C"]
