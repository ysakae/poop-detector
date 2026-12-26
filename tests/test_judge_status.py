"""判定器が使えないことを共通の枠で知らせる帯のテスト。"""

from datetime import UTC, datetime

import pytest
from support import exchange, login

from poop_detector.config import Config
from poop_detector.features.outages import Outage
from poop_detector.gui.judge_status import (
    JudgeStatus,
    assess,
    notice_for,
    refresh_app,
)

LOGGED_OUT = "Claude Code CLI にログインしていません"


def config(**values):
    base = {"review_provider": "claude", "review_model": "", "review_fallback": "codex"}
    return Config(**{**base, **values})


def problems(found):
    """判定器ごとの理由の表から problem 関数を作る。"""
    return lambda provider, model: found.get(provider)


def outage(started_at="2026-12-26T01:00:00+00:00"):
    return Outage(1, "judge", started_at, None, None)


def test_no_status_when_the_main_judge_can_be_used():
    assert assess(config(), problems({}), None, in_use=True) is None


def test_main_judge_down_but_fallback_works():
    status = assess(config(), problems({"claude": LOGGED_OUT}), None, in_use=True)
    assert status == JudgeStatus("fallback", "Claude Code CLI", LOGGED_OUT, "Codex CLI", None)


def test_every_judge_down():
    found = {"claude": LOGGED_OUT, "codex": "Codex CLI にログインしていません"}
    status = assess(config(), problems(found), None, in_use=True)
    assert status is not None
    assert (status.level, status.reason, status.fallback) == ("down", LOGGED_OUT, None)


def test_no_fallback_configured_counts_as_down():
    status = assess(config(review_fallback=""), problems({"claude": LOGGED_OUT}), None, in_use=True)
    assert status is not None
    assert status.level == "down"


def test_calls_failing_even_though_the_check_passes():
    status = assess(config(), problems({}), outage(), in_use=True)
    assert status is not None
    assert (status.level, status.since) == ("failing", "2026-12-26T01:00:00+00:00")


def test_nothing_when_no_one_uses_the_judges():
    assert assess(config(), problems({"claude": LOGGED_OUT}), None, in_use=False) is None


def test_admin_notice_names_the_reason_and_links_to_the_models_page():
    status = JudgeStatus("fallback", "Claude Code CLI", LOGGED_OUT, "Codex CLI", None)
    notice = notice_for(status, admin=True)
    assert notice is not None
    assert notice.state == "warn"
    assert "Claude Code CLI" in notice.text
    assert "Codex CLI" in notice.text
    assert LOGGED_OUT in notice.text
    assert notice.link == "/manage/models"


def test_members_are_not_bothered_while_the_fallback_works():
    status = JudgeStatus("fallback", "Claude Code CLI", LOGGED_OUT, "Codex CLI", None)
    assert notice_for(status, admin=False) is None


@pytest.mark.parametrize("level", ["down", "failing"])
def test_members_hear_only_that_ai_is_unavailable(level):
    since = "2026-12-26T01:00:00+00:00" if level == "failing" else None
    status = JudgeStatus(level, "Claude Code CLI", LOGGED_OUT, None, since)
    notice = notice_for(status, admin=False)
    assert notice is not None
    assert notice.state == "error"
    assert LOGGED_OUT not in notice.text
    assert notice.link is None
    assert "AI" in notice.text


def test_admin_notice_when_calls_keep_failing_shows_the_local_time():
    status = JudgeStatus("failing", "Claude Code CLI", None, None, "2026-12-26T01:00:00+00:00")
    notice = notice_for(status, admin=True)
    assert notice is not None
    assert notice.state == "error"
    # 日本時間に直して示す（conftest がタイムゾーンを固定している）。
    assert "12月26日 10:00" in notice.text


def banner(html):
    start = html.find('class="judge-notice')
    return "" if start < 0 else html[start : html.find("</p>", start)]


def test_banner_is_shown_on_every_page(gui):
    server, _, _ = gui
    server.app.judge_status.status = JudgeStatus("down", "Claude Code CLI", LOGGED_OUT, None, None)
    for path in ("/", "/records", "/advice"):
        _, _, body = exchange(server, "GET", path, headers=login(server), auth=False)
        text = banner(body.decode())
        assert LOGGED_OUT in text, path
        assert 'href="/manage/models"' in text


def test_banner_for_members_hides_the_details(gui):
    server, _, _ = gui
    server.app.judge_status.status = JudgeStatus("down", "Claude Code CLI", LOGGED_OUT, None, None)
    cookie = login(server, role="member")
    _, _, body = exchange(server, "GET", "/", headers=cookie, auth=False)
    text = banner(body.decode())
    assert text
    assert LOGGED_OUT not in text
    assert "/manage/models" not in text


def test_no_banner_while_the_judges_work(gui):
    server, _, _ = gui
    _, _, body = exchange(server, "GET", "/", headers=login(server), auth=False)
    assert banner(body.decode()) == ""


def test_refresh_reads_the_settings_the_runs_and_the_outages(gui, tmp_path):
    server, _, _ = gui
    app = server.app
    path = tmp_path / "config.yaml"
    path.write_text("review:\n  provider: claude\n  fallback: codex\n", encoding="utf-8")
    object.__setattr__(app, "config_path", path)
    checked = []

    def problem(provider, model):
        checked.append(provider)
        return LOGGED_OUT if provider == "claude" else None

    app.clips.judge_runs.record("claude", None, "advice", failed=False, at=datetime.now(UTC))
    refresh_app(app, problem)
    assert app.judge_status.status is not None
    assert app.judge_status.status.level == "fallback"
    assert checked == ["claude", "codex"]


def test_watch_keeps_checking_after_a_failure(monkeypatch, caplog):
    import threading

    from poop_detector.gui import judge_status

    calls = []
    twice = threading.Event()

    def refresh(app):
        calls.append(app)
        if len(calls) >= 2:
            twice.set()
        raise OSError("確認に失敗")

    monkeypatch.setattr(judge_status, "refresh_app", refresh)
    app = object()
    with judge_status.judge_status_watch(app, seconds=0.01):
        assert twice.wait(2)
    assert calls[:2] == [app, app]
    assert "OSError" in caplog.text
