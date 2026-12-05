"""カメラの H.264 を再エンコードせずに、断片化した MP4 でブラウザーへ中継できることを確かめる。"""

import shutil
import struct
import subprocess
import time

import pytest
from support import FakeProcess, camera_like_h264, fmp4_fragment, fmp4_init

from poop_detector.capture import fmp4
from poop_detector.capture.h264_relay import H264Relay, ffmpeg_command


def test_splitter_returns_the_init_segment_and_codec_then_fragments():
    init = fmp4_init(profile=0x64, compat=0x00, level=0x28)
    key = fmp4_fragment(keyframe=True, payload=b"I" * 50)
    delta = fmp4_fragment(keyframe=False, payload=b"P" * 20)
    splitter = fmp4.Splitter()
    stream = init + key + delta
    # パイプからは中途半端な長さで届くので、1バイトずつ渡しても同じ結果になる。
    parts = [part for byte in range(len(stream)) for part in splitter.feed(stream[byte : byte + 1])]

    assert parts[0] == fmp4.Init(init, "avc1.640028")
    assert parts[1] == fmp4.Fragment(key, keyframe=True)
    assert parts[2] == fmp4.Fragment(delta, keyframe=False)
    assert len(parts) == 3


def test_keyframe_comes_from_the_fragment_header_default_flags():
    # first_sample_flags がなければ、tfhd の既定のサンプルの印で判断する。
    key = fmp4_fragment(keyframe=True, payload=b"I", where="tfhd")
    delta = fmp4_fragment(keyframe=False, payload=b"P", where="tfhd")
    assert fmp4.is_keyframe(key[: struct.unpack(">I", key[:4])[0]])
    assert not fmp4.is_keyframe(delta[: struct.unpack(">I", delta[:4])[0]])


def test_splitter_rejects_streams_without_h264():
    splitter = fmp4.Splitter()
    broken = fmp4_init().replace(b"avcC", b"hvcC")
    with pytest.raises(fmp4.UnsupportedStreamError):
        list(splitter.feed(broken))
    with pytest.raises(fmp4.UnsupportedStreamError):
        list(fmp4.Splitter().feed(struct.pack(">I4s", 4, b"moof")))


@pytest.fixture
def relay_parts():
    processes = []
    commands = []

    def spawn(command, **kwargs):
        commands.append((command, kwargs))
        process = FakeProcess()
        processes.append(process)
        return process

    relay = H264Relay(
        lambda: "rtsp://user:secret@camera/stream",
        spawn=spawn,
        command=lambda source: ["ffmpeg", source],
        idle_seconds=0.2,
        stall_seconds=0.5,
        retry_seconds=60,
    )
    yield relay, processes, commands
    relay.close()


def test_relay_starts_only_for_viewers_and_hands_new_viewers_the_latest_keyframe(relay_parts):
    relay, processes, commands = relay_parts
    assert not processes
    relay.acquire()
    (process,) = processes
    # 出力は読み、エラー出力は捨てる（URL を含みうるので画面にもログにも出さない）。
    assert commands[0][1]["stderr"] == subprocess.DEVNULL
    init = fmp4_init()
    frames = [fmp4_fragment(keyframe=index % 3 == 0, payload=bytes([index])) for index in range(5)]
    process.pipe.write_bytes(init + b"".join(frames))

    ready = relay.wait_init(2)
    assert ready.data == init
    assert ready.codec == "avc1.640028"
    # 途中から見始めた人には、最後のキーフレーム（4番目）から渡す。
    generation, seq, chunks = relay.chunks_after(ready.generation, None, 1)
    assert chunks == frames[3:]
    assert generation == ready.generation

    late = fmp4_fragment(keyframe=False, payload=b"z")
    process.pipe.write_bytes(late)
    assert relay.chunks_after(ready.generation, seq, 1)[2] == [late]

    relay.release()
    assert process.killed.wait(2)
    # 見ている人がいなくなって止めたら、世代が変わり、古い世代の待ちは終わる。
    assert relay.chunks_after(ready.generation, seq, 0.1) is None


def test_lagging_viewer_skips_to_the_latest_keyframe(relay_parts, monkeypatch):
    from poop_detector.capture import h264_relay

    monkeypatch.setattr(h264_relay, "MAX_LAG_FRAGMENTS", 4)
    relay, processes, _ = relay_parts
    relay.acquire()
    processes[0].pipe.write_bytes(fmp4_init() + fmp4_fragment(keyframe=True, payload=b"a"))
    ready = relay.wait_init(2)
    _, seq, _ = relay.chunks_after(ready.generation, None, 1)
    backlog = [fmp4_fragment(keyframe=index == 3, payload=bytes([index])) for index in range(7)]
    processes[0].pipe.write_bytes(b"".join(backlog))
    time.sleep(0.2)
    # 遅れが溜まった人には、溜まった分を送らず、最後のキーフレームから送り直す。
    assert relay.chunks_after(ready.generation, seq, 1)[2] == backlog[3:]


def test_failed_start_is_not_retried_at_once(relay_parts):
    relay, processes, _ = relay_parts
    relay.acquire()
    processes[0].pipe.close_writer()  # カメラにつながらず、FFmpeg がすぐ終わった
    assert relay.wait_init(2) is None
    relay.release()
    relay.acquire()
    assert relay.wait_init(0.1) is None
    assert len(processes) == 1
    relay.release()


def test_relay_without_camera_url_does_not_start(relay_parts):
    _, processes, _ = relay_parts
    relay = H264Relay(lambda: "  ", spawn=lambda *a, **k: pytest.fail("起動しない"))
    relay.acquire()
    assert relay.wait_init(0.1) is None
    relay.release()
    relay.close()
    assert not processes


def test_stalled_camera_stops_the_relay(relay_parts):
    relay, processes, _ = relay_parts
    relay.acquire()
    processes[0].pipe.write_bytes(fmp4_init() + fmp4_fragment(keyframe=True, payload=b"a"))
    ready = relay.wait_init(2)
    # 映像が stall_seconds 届かなければ FFmpeg を止め、配信を終える（ブラウザーがつなぎ直す）。
    assert processes[0].killed.wait(2)
    deadline = time.monotonic() + 2
    while relay.chunks_after(ready.generation, None, 0.1) is not None:
        assert time.monotonic() < deadline
    relay.release()


def test_ffmpeg_command_copies_video_without_reencoding(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    command = ffmpeg_command("rtsp://camera/stream")
    joined = " ".join(command)
    assert "-c:v copy" in joined
    assert "-an" in command
    assert "-rtsp_transport tcp" in joined
    assert "frag_every_frame" in joined
    assert "-loglevel quiet" in joined
    assert command[-1] == "pipe:1"
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(OSError, match="FFmpeg"):
        ffmpeg_command("rtsp://camera/stream")


def test_real_ffmpeg_output_is_split_at_keyframes(tmp_path):
    """カメラと同じ形（High・B フレームなし・2秒ごとのキーフレーム）の人工の映像で確かめる。"""
    source = camera_like_h264(tmp_path / "camera.mp4", "320x180")
    command = ffmpeg_command(str(source))
    # RTSP の引数を外し、ファイルを読む形にする。
    del command[command.index("-rtsp_transport") : command.index("-rtsp_transport") + 2]
    output = subprocess.run(command, capture_output=True, check=True).stdout
    parts = list(fmp4.Splitter().feed(output))
    assert parts[0].codec.startswith("avc1.64")
    fragments = parts[1:]
    assert len(fragments) == 60
    assert [index for index, part in enumerate(fragments) if part.keyframe] == [0, 30]


def test_keyframe_from_per_sample_flags_and_missing_marks():
    import struct as st

    def moof(trun, extra=b""):
        box = lambda kind, body: st.pack(">I4s", 8 + len(body), kind) + body  # noqa: E731
        tfhd = box(b"tfhd", st.pack(">II", 0x020000, 1))
        return box(
            b"moof", box(b"mfhd", bytes(8)) + extra + box(b"traf", tfhd + box(b"trun", trun))
        )

    # サンプルごとの印（長さ・大きさの欄の後ろ）で判断する。
    key = st.pack(">IIiIII", 0x000701, 1, 0, 100, 50, 0x02000000)
    delta = st.pack(">IIiIII", 0x000701, 1, 0, 100, 50, 0x01010000)
    assert fmp4.is_keyframe(moof(key, extra=st.pack(">I4s", 8, b"skip")))
    assert not fmp4.is_keyframe(moof(delta))
    # 印がどこにもなければ、キーフレームとみなさない。
    assert not fmp4.is_keyframe(moof(st.pack(">IIi", 0x000001, 1, 0)))


def test_splitter_ignores_media_data_without_a_fragment_header():
    splitter = fmp4.Splitter()
    list(splitter.feed(fmp4_init()))
    assert list(splitter.feed(struct.pack(">I4s", 9, b"mdat") + b"x")) == []
    with pytest.raises(fmp4.UnsupportedStreamError):
        list(fmp4.Splitter().feed(struct.pack(">I4s", 1, b"moof")))
    with pytest.raises(fmp4.UnsupportedStreamError):
        fmp4.codec_of(b"moov")


def test_relay_keeps_only_the_frames_since_the_previous_keyframe(relay_parts):
    relay, processes, _ = relay_parts
    relay.acquire()
    early = fmp4_fragment(keyframe=False, payload=b"0")  # キーフレームの前は渡せないので捨てる
    frames = [fmp4_fragment(keyframe=index % 2 == 0, payload=bytes([index])) for index in range(6)]
    processes[0].pipe.write_bytes(fmp4_init() + early + b"".join(frames))
    ready = relay.wait_init(2)
    deadline = time.monotonic() + 2
    while len(relay._fragments) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    assert [item[1] for item in relay._fragments] == frames[2:]
    # 手元にない番号から続けようとした人は、最後のキーフレームから送り直す。
    assert relay.chunks_after(ready.generation, 0, 1)[2] == frames[4:]
    relay.release()


def test_relay_reports_ffmpeg_that_cannot_start_or_sends_garbage():
    def broken(*args, **kwargs):
        raise OSError("ffmpeg がない")

    relay = H264Relay(lambda: "rtsp://camera", spawn=broken)
    relay.acquire()
    assert relay.wait_init(0.1) is None
    relay.close()

    process = FakeProcess()
    relay = H264Relay(lambda: "rtsp://camera", spawn=lambda *a, **k: process)
    relay.acquire()
    process.pipe.write_bytes(struct.pack(">I4s", 8, b"moof"))  # 先頭のない、壊れた出力
    assert relay.wait_init(2) is None
    relay.close()


def test_relay_gives_up_when_the_camera_never_sends_the_init():
    process = FakeProcess()
    relay = H264Relay(lambda: "rtsp://camera", spawn=lambda *a, **k: process, start_seconds=0.2)
    relay.acquire()
    assert relay.wait_init(2) is None
    assert process.killed.is_set()
    relay.close()
