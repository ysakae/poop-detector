"""動画から確定する記録の候補（ClipLabels.record_candidates）を検証する。"""

from datetime import UTC, datetime, timedelta

import numpy as np

from poop_detector.records.events import Store
from poop_detector.video.clips import ClipStore

START = datetime(2026, 11, 22, 13, 0, tzinfo=UTC)


def set_times(store, event_id, timestamp, actual_start=None, actual_end=None):
    with store.connect() as db:
        db.execute(
            "UPDATE events SET timestamp=?, actual_start=?, actual_end=? WHERE id=?",
            (
                timestamp.isoformat(),
                actual_start.isoformat() if actual_start else None,
                actual_end.isoformat() if actual_end else None,
                event_id,
            ),
        )


def detection(store, at):
    event_id = store.record(np.full((20, 20, 3), 150, np.uint8), 0.1, None, 1)
    set_times(store, event_id, at)
    return event_id


def test_candidates_are_read_only_around_the_clip(tmp_path, monkeypatch):
    # 動画の画面は選んだ動画ごとに候補を作るので、1年分の検知と記録を全件読まない。
    store = Store(tmp_path)
    clips = ClipStore(tmp_path)
    second = timedelta(seconds=1)
    detection(store, START - 31 * second)
    early = detection(store, START - 29 * second)
    late = detection(store, START + 89 * second)
    detection(store, START + 91 * second)
    own = detection(store, START - timedelta(hours=3))
    # 動画より前に始まり、動画の30秒前より後に終わった記録は重なる。
    long = store.add_excretion("urine", (START - timedelta(minutes=10)).isoformat())
    set_times(store, long, START, START - timedelta(minutes=10), START - 20 * second)
    ended = store.add_excretion("urine", (START - timedelta(minutes=10)).isoformat())
    set_times(store, ended, START, START - timedelta(minutes=10), START - 40 * second)
    # 東京の時差で書かれた古い記録も時刻で比べる。
    tokyo = store.add_excretion("feces", "2026-11-22T22:00:30+09:00")
    store.add_excretion("feces", (START + 10 * second).isoformat(), location="outside_pen")
    clip_id = clips.request(event_id=own)
    clips.update(clip_id, status="ready", duration=60, start_at=START.isoformat())
    clip = clips.get(clip_id)

    def refuse(*args, **kwargs):
        raise AssertionError("検知と記録を全件読んだ")

    monkeypatch.setattr(Store, "list", refuse)

    candidates = [record["id"] for record in clips.labels.record_candidates(clip)]

    assert sorted(candidates) == sorted([own, early, late, long, tokyo])
