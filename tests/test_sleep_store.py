"""睡眠の記録のストア（SleepStore）のテスト。"""

from datetime import UTC, datetime, timedelta

import pytest

from poop_detector.features.sleep_store import MinuteRecord, SleepStore
from poop_detector.records.database import events_database


def test_write_and_read_minutes(tmp_path):
    store = SleepStore(events_database(tmp_path))
    at = datetime(2026, 11, 20, 3, 0, tzinfo=UTC)
    store.write_minutes(
        [MinuteRecord(at, "asleep", 60), MinuteRecord(at + timedelta(minutes=1), "absent", 45)]
    )
    store.write_minutes([MinuteRecord(at, "awake", 50)])
    rows = store.minutes(at, at + timedelta(hours=1))
    assert [(r.state, r.observed_seconds) for r in rows] == [("awake", 50), ("absent", 45)]


def test_minutes_range_is_half_open_and_sorted(tmp_path):
    store = SleepStore(events_database(tmp_path))
    at = datetime(2026, 11, 20, 3, 0, tzinfo=UTC)
    store.write_minutes([MinuteRecord(at + timedelta(minutes=m), "asleep", 60) for m in (2, 0, 1)])
    rows = store.minutes(at, at + timedelta(minutes=2))
    assert [r.minute for r in rows] == [at, at + timedelta(minutes=1)]


def test_write_minutes_rejects_unknown_state(tmp_path):
    store = SleepStore(events_database(tmp_path))
    at = datetime(2026, 11, 20, 3, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match="不正"):
        store.write_minutes([MinuteRecord(at, "dozing", 60)])


def test_detection_hours_accumulate(tmp_path):
    store = SleepStore(events_database(tmp_path))
    hour = datetime(2026, 11, 20, 3, tzinfo=UTC)
    store.add_detection(hour, 10, 4)
    store.add_detection(hour, 5, 5)
    assert store.detection_hours(hour, hour + timedelta(hours=1)) == {hour: (15, 9)}


def _python_hours(store, start, end, daytime):
    """分の記録を Python で現地の（日, 時）ごとに数える（SQL の集計と比べる基準）。"""
    totals = {}
    for record in store.minutes(start, end):
        if record.state == "unknown":
            continue
        local = record.minute.astimezone()
        asleep, observed, day_asleep = totals.get((local.date(), local.hour), (0, 0, 0))
        is_asleep = record.state == "asleep"
        in_day = is_asleep and daytime[0] <= local.time() < daytime[1]
        totals[(local.date(), local.hour)] = (asleep + is_asleep, observed + 1, day_asleep + in_day)
    return totals


@pytest.mark.parametrize("zone", ["Asia/Tokyo", "Europe/London", "Australia/Lord_Howe"])
def test_local_hours_match_counting_each_minute(tmp_path, monkeypatch, zone):
    # 睡眠の画面・ホーム・いつもとの違いは数週間分の分の記録を数える。SQL でまとめても、
    # 夏時間の切り替え（30分ずれる地域も）をまたいで、分ごとに数えたときと同じになる。
    import time as clock
    from datetime import time

    monkeypatch.setenv("TZ", zone)
    clock.tzset()
    store = SleepStore(events_database(tmp_path))
    start = datetime(2026, 3, 25, tzinfo=UTC)
    states = ["asleep", "awake", "absent", "unknown"]
    store.write_minutes(
        [
            MinuteRecord(start + timedelta(minutes=i), states[(i * 7 + i // 97) % 4], 60.0)
            for i in range(0, 60 * 24 * 21, 3)
        ]
    )
    daytime = (time(9, 7), time(17, 52))
    begin, end = start + timedelta(hours=5), start + timedelta(days=20)
    expected = _python_hours(store, begin, end, daytime)
    assert store.local_hours(begin, end, daytime) == expected
