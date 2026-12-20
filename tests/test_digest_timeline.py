"""お留守番や夜の区間の年表（features.digest_timeline.collect）を検証する。"""

from datetime import UTC, datetime, timedelta

import numpy as np

from poop_detector.features.digest_timeline import collect
from poop_detector.records.events import Store
from poop_detector.video.clips import ClipStore

START = datetime(2026, 11, 22, 13, 0, tzinfo=UTC)
END = START + timedelta(hours=9)
LABELS = {"manual": "手動"}


def set_timestamp(store, event_id, at):
    with store.connect() as db:
        db.execute("UPDATE events SET timestamp=? WHERE id=?", (at.isoformat(), event_id))


def detection(store, at):
    event_id = store.record(np.full((20, 20, 3), 150, np.uint8), 0.1, None, 1)
    set_timestamp(store, event_id, at)
    return event_id


def clip(clips, at, status="ready"):
    clip_id = clips.request(source="manual", require_live=False)
    clips.update(clip_id, status=status, path=f"clips/{clip_id}.mp4")
    with clips.connect() as db:
        db.execute("UPDATE clips SET requested_at=? WHERE id=?", (at.isoformat(), clip_id))
    return clip_id


def refuse(*args, **kwargs):
    raise AssertionError("台帳を全件読んだ")


def test_collect_reads_only_the_period(tmp_path, monkeypatch):
    # 1年分の台帳（動画2万本）から1夜分を集めるので、全件を読んでから絞らない。
    store = Store(tmp_path)
    clips = ClipStore(tmp_path)
    before = detection(store, START - timedelta(seconds=1))
    first = detection(store, START)
    last = detection(store, END - timedelta(seconds=1))
    detection(store, END)
    # 実際の開始が区間の中なら、検知の時刻が外でも区間の記録。
    urine = store.add_excretion("urine", (START + timedelta(hours=1)).isoformat())
    set_timestamp(store, urine, END + timedelta(hours=2))
    # 東京の時差で書かれた古い記録も、時刻で比べる。
    feces = store.add_excretion("feces", "2026-11-23T05:30:00+09:00")
    store.add_excretion("feces", "2026-11-23T07:30:00+09:00")
    inside = clip(clips, START + timedelta(minutes=5))
    clip(clips, START + timedelta(minutes=6), status="encoding")
    clip(clips, START - timedelta(minutes=1))
    clip(clips, END)
    edge = clip(clips, END - timedelta(microseconds=1))
    monkeypatch.setattr(Store, "list", refuse)
    monkeypatch.setattr(ClipStore, "list", refuse)

    content = collect(store, clips, tmp_path, START, END, LABELS)

    refs = [(entry.kind, entry.ref) for entry in content.entries]
    assert refs == [
        ("detection", first),
        ("clip", inside),
        ("record", urine),
        ("record", feces),
        ("detection", last),
        ("clip", edge),
    ]
    assert before not in {ref for _, ref in refs}
    assert content.entries[1].text == "動画（手動）"
