"""「一緒にお出かけ」（家族も犬も家にいない間）の台帳と、帰宅予定日の確認を検証する。"""

import sqlite3
from datetime import date, datetime, timedelta

import pytest

from poop_detector.records.absences import AwayMode
from poop_detector.records.away_periods import AwayPeriods
from poop_detector.records.database import (
    LATEST_VERSION,
    MIGRATIONS,
    Database,
    events_database,
    schema_version,
)
from poop_detector.records.outings import OutingActiveError, Outings


@pytest.fixture
def outings(tmp_path):
    return Outings(events_database(tmp_path))


def test_start_and_end(outings):
    assert outings.current() is None
    outings.start("母", date(2026, 12, 27))
    current = outings.current()
    assert current is not None
    assert current.planned_return == date(2026, 12, 27)
    assert current.ended_at is None
    outings.end("父")
    assert outings.current() is None
    [finished] = outings.recent()
    assert finished.ended_at is not None


def test_start_twice_keeps_first(outings):
    outings.start("母", None)
    first = outings.current()
    outings.start("父", date(2026, 12, 30))
    assert outings.current() == first
    assert len(outings.recent()) == 1


def test_end_without_outing_does_nothing(outings):
    outings.end("母")
    assert outings.recent() == []


def test_start_ends_rusuban(tmp_path):
    database = events_database(tmp_path)
    AwayMode(database).set_away(True, "母")
    Outings(database).start("母", None)
    assert AwayMode(database).since() is None
    period = AwayPeriods(database).latest_finished()
    assert period is not None
    assert period.ended_at is not None


def test_rusuban_refused_while_outing(tmp_path):
    database = events_database(tmp_path)
    Outings(database).start("母", None)
    with pytest.raises(OutingActiveError):
        AwayMode(database).set_away(True, "母")
    assert AwayMode(database).since() is None
    # 在宅に戻す側はいつでもよい。
    AwayMode(database).set_away(False, "母")


def test_overdue_after_planned_day(outings):
    outings.start("母", date(2026, 12, 27))
    morning = datetime(2026, 12, 28, 8, 59).astimezone()
    assert outings.overdue(morning) is None
    late = datetime(2026, 12, 28, 9, 0).astimezone()
    current = outings.overdue(late)
    assert current is not None
    outings.mark_reminded(current.id)
    assert outings.overdue(late + timedelta(days=1)) is None


def test_overdue_needs_planned_return(outings):
    outings.start("母", None)
    assert outings.overdue(datetime(2030, 1, 1).astimezone()) is None


def test_between_returns_overlapping(outings):
    outings.start("母", None)
    outings.end("母")
    [period] = outings.recent()
    assert outings.between(
        period.started_at - timedelta(hours=1), period.started_at + timedelta(seconds=1)
    )
    assert not outings.between(
        period.started_at - timedelta(hours=2), period.started_at - timedelta(hours=1)
    )


def test_v51_database_gains_outings(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        for migration in MIGRATIONS[:51]:
            migration(db)
        db.execute("PRAGMA user_version = 51")
        db.execute(
            "INSERT INTO away_mode (id, away_since, changed_by) "
            "VALUES (1, '2026-12-15T00:00:00+00:00', '母')"
        )
    with Database(path).connect() as db:
        assert schema_version(db) == LATEST_VERSION
        assert db.execute("SELECT count(*) FROM outings").fetchone()[0] == 0
        assert db.execute("SELECT away_since FROM away_mode").fetchone()[0]
    # 続いている区間は1つまで。
    insert = "INSERT INTO outings (id, started_at) VALUES (?, '2026-12-15T00:00:00+00:00')"
    with Database(path).connect() as db:
        db.execute(insert, ("a",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("b",))


# --- 画面 ---


def _watch_panel(server, cookie):
    import re

    from support import exchange

    _, _, body = exchange(server, "GET", "/", headers=cookie, auth=False)
    panel = re.search(
        r'<section [^>]*aria-labelledby="watch-title".*?</section>', body.decode(), re.S
    )
    assert panel, "見守りのカードがありません"
    return panel[0]


def test_home_starts_and_ends_outing(gui):
    from support import login, submit

    server, store, _ = gui
    database = store.database
    cookie = login(server, role="member")
    AwayMode(database).set_away(True, "母")
    panel = _watch_panel(server, cookie)
    assert "一緒にお出かけ" in panel
    status, _ = submit(server, "/outing", {"outing": "1", "return": "2026-12-27"}, page="/")
    assert status == 303
    current = Outings(database).current()
    assert current is not None
    assert current.planned_return == date(2026, 12, 27)
    assert AwayMode(database).since() is None
    panel = _watch_panel(server, cookie)
    assert "お出かけ中" in panel
    assert "帰宅した" in panel
    # お出かけの間は、お留守番の切り替えを出さない。
    assert "お留守番を始める" not in panel
    status, _ = submit(server, "/away", {"away": "1"}, page="/")
    assert status == 400
    status, _ = submit(server, "/outing", {"outing": "0"}, page="/")
    assert status == 303
    assert Outings(database).current() is None
    assert "お留守番を始める" in _watch_panel(server, cookie)


def test_outing_without_return_date(gui):
    from support import submit

    server, store, _ = gui
    status, _ = submit(server, "/outing", {"outing": "1", "return": ""}, page="/")
    assert status == 303
    current = Outings(store.database).current()
    assert current is not None
    assert current.planned_return is None


@pytest.mark.parametrize("fields", [{"outing": "maybe"}, {"outing": "1", "return": "12/27"}])
def test_outing_rejects_bad_input(gui, fields):
    from support import submit

    server, store, _ = gui
    status, _ = submit(server, "/outing", fields, page="/")
    assert status == 400
    assert Outings(store.database).current() is None
