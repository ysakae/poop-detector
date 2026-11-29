"""外の回線で見るための軽い版の動画を作る・配る・録画と一緒に消すことの回帰テスト。"""

import shutil
import zipfile
from datetime import UTC, datetime, timedelta

import cv2
import numpy as np
import pytest
from support import exchange, write_video

from poop_detector.records.backup import create_backup
from poop_detector.video import light_video
from poop_detector.video.clip_storage import cleanup_selected
from poop_detector.video.clips import ClipStore
from poop_detector.video.light_video import HEIGHT, ensure_light, light_path
from poop_detector.video.recording import MERGE_GRACE_SECONDS, ClipCollector

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg が必要です")


def playable_clip(clips, *, size=(720, 1280), days_ago=0):
    """再生できる人工の動画を1本登録し、(ID, 動画のパス) を返す。"""
    clip_id = clips.request()
    relative = f"clips/{clip_id}.mp4"
    frame = np.zeros((*size, 3), np.uint8)
    cv2.circle(frame, (size[1] // 2, size[0] // 2), size[0] // 4, (60, 120, 200), -1)
    write_video(clips.root / relative, frame)
    clips.update(clip_id, status="ready", path=relative, duration=2, trigger_offset=1)
    requested = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    with clips.store.connect() as db:
        db.execute("UPDATE clips SET requested_at=? WHERE id=?", (requested, clip_id))
    return clip_id, clips.root / relative


def video_size(path):
    capture = cv2.VideoCapture(str(path))
    try:
        return (
            int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT)),
            int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)),
            int(capture.get(cv2.CAP_PROP_FRAME_COUNT)),
        )
    finally:
        capture.release()


@needs_ffmpeg
def test_light_video_is_a_smaller_copy_next_to_the_video(tmp_path):
    clips = ClipStore(tmp_path)
    clip_id, video = playable_clip(clips)

    path = ensure_light(clips, clips.get(clip_id))

    assert path == light_path(video) == video.with_name(f"{clip_id}.light.mp4")
    # 縦横比を保って高さを HEIGHT にそろえ、コマ数（長さ）は変えない。
    assert video_size(path) == (HEIGHT, 1280 * HEIGHT // 720, 10)
    assert path.stat().st_size < video.stat().st_size
    assert list((tmp_path / "clips").glob("*.part.mp4")) == []
    # 2回目は作り直さず、同じファイルを返す。
    before = path.stat().st_mtime_ns
    assert ensure_light(clips, clips.get(clip_id)) == path
    assert path.stat().st_mtime_ns == before


@needs_ffmpeg
def test_small_video_is_not_enlarged(tmp_path):
    clips = ClipStore(tmp_path)
    clip_id, _ = playable_clip(clips, size=(180, 320))

    path = ensure_light(clips, clips.get(clip_id))

    assert video_size(path)[:2] == (180, 320)


def test_unreadable_or_missing_video_has_no_light_version(tmp_path):
    clips = ClipStore(tmp_path)
    broken = clips.request()
    (tmp_path / "clips" / f"{broken}.mp4").write_bytes(b"not a video")
    clips.update(broken, status="ready", path=f"clips/{broken}.mp4", duration=1)
    queued = clips.request()

    assert ensure_light(clips, clips.get(broken)) is None
    assert ensure_light(clips, clips.get(queued)) is None
    assert ensure_light(clips, None) is None
    assert sorted(path.name for path in (tmp_path / "clips").iterdir()) == [f"{broken}.mp4"]


def test_missing_ffmpeg_gives_no_light_version(tmp_path, monkeypatch):
    clips = ClipStore(tmp_path)
    clip_id, _ = playable_clip(clips, size=(90, 160))
    monkeypatch.setattr(light_video.shutil, "which", lambda name: None)

    assert ensure_light(clips, clips.get(clip_id)) is None


@needs_ffmpeg
def test_recording_saves_a_light_version_with_the_video(tmp_path):
    frame = np.full((90, 160, 3), 128, np.uint8)

    def encode(samples, path, fps):
        write_video(path, frame)
        return len(samples) / fps

    with ClipCollector(tmp_path, before=1, after=1, fps=1, encoder=encode) as collector:
        collector.feed(frame, now=0)
        clip_id = collector.trigger(source="detected", now=0)
        for sec in range(1, 2 + MERGE_GRACE_SECONDS + 1):
            collector.feed(frame, now=sec)
            collector.poll(now=sec)
        collector.drain()
        assert collector.store.get(clip_id)["status"] == "ready"

    assert (tmp_path / "clips" / f"{clip_id}.light.mp4").is_file()


@needs_ffmpeg
def test_route_serves_the_light_version_when_asked(gui):
    server, store, _ = gui
    clips = ClipStore(store.root)
    clip_id, video = playable_clip(clips, size=(360, 640))

    status, sent, body = exchange(server, "GET", f"/clip-video?id={clip_id}&light=1")
    assert status == 200
    assert body == light_path(video).read_bytes()
    assert sent["Content-Type"] == "video/mp4"
    # 元の動画とは別の ETag にし、端末に預けた元の動画と取り違えない。
    original = exchange(server, "GET", f"/clip-video?id={clip_id}")
    assert original[2] == video.read_bytes()
    assert original[1]["ETag"] != sent["ETag"]
    status, _, part = exchange(
        server, "GET", f"/clip-video?id={clip_id}&light=1", headers={"Range": "bytes=0-3"}
    )
    assert (status, part) == (206, body[:4])


def test_route_falls_back_to_the_video_without_a_light_version(gui, monkeypatch):
    server, store, _ = gui
    clips = ClipStore(store.root)
    clip_id = clips.request()
    (store.root / "clips" / f"{clip_id}.mp4").write_bytes(b"original video")
    clips.update(clip_id, status="ready", path=f"clips/{clip_id}.mp4", duration=1)
    monkeypatch.setattr(light_video.shutil, "which", lambda name: None)

    status, _, body = exchange(server, "GET", f"/clip-video?id={clip_id}&light=1")

    assert (status, body) == (200, b"original video")
    assert exchange(server, "GET", "/clip-video?id=nothing&light=1")[0] == 404


def test_cleanup_removes_the_light_version_with_the_video(tmp_path):
    clips = ClipStore(tmp_path)
    clip_id, video = playable_clip(clips, size=(90, 160), days_ago=40)
    light_path(video).write_bytes(b"light")

    assert cleanup_selected(clips, [clip_id], 30) == (1, 0)

    assert not video.exists()
    assert not light_path(video).exists()


def test_backup_leaves_out_the_light_version(tmp_path):
    clips = ClipStore(tmp_path)
    _, video = playable_clip(clips, size=(90, 160))
    light_path(video).write_bytes(b"light")
    archive = tmp_path / "backup.zip"

    create_backup(tmp_path, archive, include_clips=True)

    names = zipfile.ZipFile(archive).namelist()
    assert f"clips/{video.name}" in names
    assert not any(name.endswith(".light.mp4") for name in names)


def test_clip_page_offers_the_light_version(gui):
    server, store, _ = gui
    clips = ClipStore(store.root)
    clip_id = clips.request()
    (store.root / "clips" / f"{clip_id}.mp4").write_bytes(b"video")
    clips.update(clip_id, status="ready", path=f"clips/{clip_id}.mp4", duration=1)

    _, _, body = exchange(server, "GET", f"/clips?id={clip_id}")

    page = body.decode()
    assert f'data-light-src="/clip-video?id={clip_id}&amp;light=1"' in page
    assert 'data-video-saver aria-pressed="false"' in page
