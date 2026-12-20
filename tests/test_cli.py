"""CLI の各サブコマンドの分岐を、偽のカメラと一時ディレクトリで検証する。"""

import json
import socket
from http.client import HTTPConnection
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml
from support import request, spot_scene, submit

from poop_detector.commands import context, setup
from poop_detector.config import CONNECTION_KEYS, Config
from poop_detector.detection.roi import ROI, PolygonROI
from poop_detector.detection.scene import load_baseline, save_baseline
from poop_detector.features.tray_registration import TrayRegistration
from poop_detector.gui.accounts import Accounts
from poop_detector.gui.sessions import SessionStore
from poop_detector.main import main
from poop_detector.records.database import events_database
from poop_detector.records.events import Store
from poop_detector.web_address import WebOptions

SECRET_URL = "rtsp://private:secret@camera.invalid/live"


class StillCamera:
    """main の Camera の代わりに、同じフレームを返し続ける。"""

    generation = 1
    healthy = True
    timeout_ms = 100

    def __init__(self, frame):
        self.frame = frame

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return None if self.frame is None else self.frame.copy()


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """一時ディレクトリを作業場所にし、接続情報を消した状態で CLI を呼べるようにする。

    run(*args) は --config を付けて main を呼び、root はデータの保存先。
    """
    monkeypatch.chdir(tmp_path)
    for key in CONNECTION_KEYS:
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "data"
    (tmp_path / "config.yaml").write_text(f"data_dir: {root}\n")

    def run(*args):
        return main(["--config", "config.yaml", *args])

    return SimpleNamespace(run=run, root=root, path=tmp_path, monkeypatch=monkeypatch)


def use_camera(env, frame):
    env.monkeypatch.setenv("POOP_RTSP_URL", SECRET_URL)
    env.monkeypatch.setattr(context, "Camera", lambda *args: StillCamera(frame))
    env.monkeypatch.setattr(setup, "has_display", lambda: True)


def register_scene(env, roi=None):
    """ROI と基準画像を登録済みの状態にして、基準画像を返す。"""
    roi = roi or ROI(0, 0, 1, 1)
    baseline, _ = spot_scene()
    env.root.mkdir(parents=True, exist_ok=True)
    roi.save(env.root / "roi.json")
    save_baseline(env.root / "baseline" / "empty.png", roi.crop(baseline), roi)
    return baseline


# --- 入口と共通の扱い ---


def test_cli_help_and_missing_url(cli_env, capsys):
    assert cli_env.run("check-camera") == 2
    assert "RTSP" in capsys.readouterr().err
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0


def test_baseline_and_roi_cli_do_not_overwrite(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(f"data_dir: {tmp_path}\n")
    (tmp_path / "roi.json").write_text("{}")
    monkeypatch.setenv("POOP_RTSP_URL", SECRET_URL)
    monkeypatch.setattr(setup, "has_display", lambda: True)
    assert main(["--config", str(config), "setup-roi"]) == 2
    assert "secret" not in capsys.readouterr().err
    assert (tmp_path / "roi.json").read_text() == "{}"


def test_baseline_rejects_changed_roi(tmp_path):
    baseline, _ = spot_scene()
    roi = ROI(0, 0, 0.5, 0.5)
    path = tmp_path / "empty.png"
    save_baseline(path, baseline, roi)
    assert load_baseline(path, roi).shape == baseline.shape
    with pytest.raises(ValueError, match="ROIが変わっています"):
        load_baseline(path, ROI(0.5, 0.5, 0.5, 0.5))


def test_errors_never_print_the_camera_url(cli_env, capsys):
    use_camera(cli_env, None)
    assert cli_env.run("check-camera") == 2
    err = capsys.readouterr().err
    assert "secret" not in err
    assert "映像を取得できません" in err


# --- 範囲と基準画像の登録 ---


def test_check_camera_reports_frame_size(cli_env, capsys):
    baseline, _ = spot_scene()
    use_camera(cli_env, baseline)
    assert cli_env.run("check-camera") == 0
    assert "200x200" in capsys.readouterr().out


def test_setup_roi_and_capture_baseline_require_replace_to_overwrite(cli_env):
    baseline, _ = spot_scene()
    use_camera(cli_env, baseline)
    cli_env.monkeypatch.setattr(setup.cv2, "selectROI", lambda *args: (20, 20, 100, 100))
    cli_env.monkeypatch.setattr(setup.cv2, "destroyAllWindows", lambda: None)
    cli_env.root.mkdir()

    assert cli_env.run("setup-roi") == 0
    roi = ROI.load(cli_env.root / "roi.json")
    assert roi.pixels(200, 200) == (20, 20, 100, 100)
    assert cli_env.run("setup-roi") == 2

    assert cli_env.run("capture-baseline") == 0
    saved = load_baseline(cli_env.root / "baseline" / "empty.png", roi)
    assert saved.shape == (100, 100, 3)
    assert cli_env.run("capture-baseline") == 2
    assert cli_env.run("capture-baseline", "--replace") == 0


@pytest.mark.parametrize(
    ("option", "filename"), [("--polygon", "roi.json"), ("--outside", "outside-roi.json")]
)
def test_setup_roi_polygon_options_save_to_their_files(cli_env, option, filename):
    baseline, _ = spot_scene()
    use_camera(cli_env, baseline)
    polygon = PolygonROI([[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]])
    cli_env.monkeypatch.setattr(setup, "select_polygon", lambda *args: polygon)
    cli_env.root.mkdir()
    assert cli_env.run("setup-roi", option) == 0
    assert ROI.load(cli_env.root / filename) == polygon


def test_setup_needs_a_display(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    cli_env.monkeypatch.setattr(setup, "has_display", lambda: False)
    assert cli_env.run("setup-roi") == 2
    assert cli_env.run("setup-activity-map") == 2
    assert "画面が必要" in capsys.readouterr().err


def test_setup_activity_map_requires_replace_to_overwrite(cli_env, capsys):
    from poop_detector.features.activity_map import ActivityLayout

    baseline, _ = spot_scene()
    use_camera(cli_env, baseline)
    floor = PolygonROI([[0.1, 0.1], [0.9, 0.2], [0.8, 0.9], [0.2, 0.8]])
    cli_env.monkeypatch.setattr(setup, "select_polygon", lambda *args: floor)
    cli_env.root.mkdir()
    assert cli_env.run("setup-activity-map") == 0
    first = ActivityLayout.load(cli_env.root).id
    assert cli_env.run("setup-activity-map") == 2
    assert "--replace" in capsys.readouterr().err
    assert cli_env.run("setup-activity-map", "--replace") == 0
    assert ActivityLayout.load(cli_env.root).id != first


def test_capture_baseline_with_tray_tracking_rejects_a_frame_without_tray(cli_env, capsys):
    baseline, _ = spot_scene()
    use_camera(cli_env, baseline)
    register_scene(cli_env)
    assert cli_env.run("capture-baseline", "--replace", "--track-tray") == 2
    assert capsys.readouterr().err.strip()
    assert not (cli_env.root / "baseline" / "tray-reference.png").exists()


# --- 記録とラベル ---


def test_record_commands_store_and_list_excretions(cli_env, capsys):
    store = Store(cli_env.root)
    event = store.record(spot_scene()[1], 0.3, "2026-11-01T00:00:00+00:00", 1)

    assert cli_env.run("feedback", event, "true", "--type", "urine", "--note", "朝") == 0
    assert cli_env.run("feedback", event, "true", "--start", "2026-11-01T09:00:00+09:00") == 0
    row = next(r for r in Store(cli_env.root).list() if r["id"] == event)
    assert row["excretion_type"] == "urine"
    assert row["note"] == "朝"

    assert cli_env.run("acknowledge", event) == 0
    acknowledged = next(r for r in Store(cli_env.root).list() if r["id"] == event)
    assert acknowledged["acknowledged"] == 1

    assert cli_env.run("missed", "--start", "2026-11-01T10:00:00+09:00", "--type", "feces") == 0
    assert cli_env.run("record", "--type", "feces", "--start", "2026-11-01T11:00:00+09:00") == 0
    capsys.readouterr()

    assert cli_env.run("records") == 0
    assert len(json.loads(capsys.readouterr().out)) >= 2
    assert cli_env.run("events") == 0
    assert event in {row["id"] for row in json.loads(capsys.readouterr().out)}
    assert cli_env.run("metrics") == 0
    assert json.loads(capsys.readouterr().out)["missed"] == 1


def test_record_command_accepts_outside_pen(cli_env):
    assert (
        cli_env.run(
            "record",
            "--type",
            "urine",
            "--start",
            "2026-11-01T11:00:00+09:00",
            "--location",
            "outside_pen",
        )
        == 0
    )
    (saved,) = Store(cli_env.root).records()
    assert saved["location"] == "outside_pen"


def test_record_commands_require_timezone_in_times(cli_env, capsys):
    assert cli_env.run("record", "--type", "feces", "--start", "2026-11-01T11:00:00") == 2
    assert "タイムゾーンが必要です" in capsys.readouterr().err
    assert Store(cli_env.root).records() == []


def test_gui_passes_settings_to_the_server(cli_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "poop_detector.gui.server.serve", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    (cli_env.path / "config.yaml").write_text(
        f"data_dir: {cli_env.root}\npet_name: ポチ\nclip_disk_mb: 64\n"
        "features: {video_review: true}\n"
    )
    assert cli_env.run("gui", "--port", "0", "--no-browser") == 0
    assert calls == [
        (
            (cli_env.root, 0, False),
            {
                "disk_mb": 64,
                "pet_name": "ポチ",
                "web": WebOptions(port=0),
                # 管理 › 設定が書き換える設定ファイル（--config の値）。
                "config_path": "config.yaml",
                "manual_only": False,
                "restart": None,
                "review_enabled": True,
            },
        )
    ]


def test_gui_uses_the_configured_address_unless_a_port_is_given(cli_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "poop_detector.gui.server.serve", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    write_config(
        cli_env,
        "gui: {port: 9100, public_url: 'https://toilet.example.com', trusted_proxies: ''}\n",
    )
    assert cli_env.run("gui", "--no-browser") == 0
    assert cli_env.run("gui", "--no-browser", "--port", "9200") == 0
    first, second = (kwargs["web"] for _, kwargs in calls)
    assert (calls[0][0][1], first.port, first.public_url) == (
        9100,
        9100,
        "https://toilet.example.com",
    )
    assert first.trusted_proxies == ""
    assert (calls[1][0][1], second.port) == (9200, 9200)


def test_old_gui_command_is_rejected(cli_env):
    with pytest.raises(SystemExit) as exit_info:
        cli_env.run("label-gui", "--help")
    assert exit_info.value.code == 2


@pytest.mark.parametrize("monitor_fails", [False, True])
def test_run_with_gui_serves_management_and_releases_port(cli_env, monkeypatch, monitor_fails):
    from poop_detector.commands import run
    from poop_detector.gui import server

    baseline = register_scene(cli_env)
    use_camera(cli_env, baseline)
    write_config(cli_env, "pet_name: ポチ\nclips: {enabled: false}\n")
    urls = []
    requests = []

    def announce(base, *, opened, public_url=None, has_users=True):
        urls.append(urlsplit(base))
        assert not opened

    def monitor(*args, **kwargs):
        url = urls[0]
        database = events_database(cli_env.root)
        user = Accounts(database).users.create("家族A", "admin")
        cookie = f"poop_detector_session={SessionStore(database).create(user)}"
        conn = HTTPConnection(url.hostname, url.port, timeout=3)
        try:
            conn.request("GET", "/manage", headers={"Cookie": cookie})
            page = conn.getresponse()
            requests.append(page.status)
            assert "ポチ".encode() in page.read()
        finally:
            conn.close()
        if monitor_fails:
            raise RuntimeError("監視が失敗")

    monkeypatch.setattr(server, "announce", announce)
    monkeypatch.setattr(run.Monitor, "run", monitor)
    assert cli_env.run("run", "--gui", "--gui-port", "0", "--no-browser") == int(monitor_fails)
    assert requests == [200]
    with socket.socket() as connection:
        assert connection.connect_ex((urls[0].hostname, urls[0].port)) != 0


def test_run_with_gui_restarts_after_monitor_cleanup(cli_env, monkeypatch):
    from poop_detector.commands import run
    from poop_detector.gui import server

    baseline = register_scene(cli_env)
    closed = []

    class Camera(StillCamera):
        """起動のたびに作り直され、終了時に閉じるカメラ。"""

        def __exit__(self, *args):
            closed.append(self)

    use_camera(cli_env, baseline)
    monkeypatch.setattr(context, "Camera", lambda *args: Camera(baseline))
    write_config(cli_env, "pet_name: 初回\nclips: {enabled: false}\n")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    servers = []
    make_server = server.make_server

    def capture_server(*args, **kwargs):
        gui = make_server(*args, **kwargs)
        servers.append(gui)
        if len(servers) > 1:
            gui.test_cookie = servers[0].test_cookie
        return gui

    def monitor(self, _max_frames, *, stop_requested):
        gui = servers[-1]
        assert gui.app.preview.in_memory
        status = json.loads(request(gui, "GET", "/manage/restart")[1])
        assert status["ready"]
        assert status["command"] == "run"
        if len(servers) == 1:
            gui.app.store.record(baseline, 0.1, None, 1)
            fields = {"generation": status["generation"], "confirm": "yes"}
            assert submit(gui, "/manage/restart", fields)[0] == 202
            assert stop_requested()
            write_config(cli_env, "pet_name: 再起動後\nclips: {enabled: false}\n")
        else:
            assert len(closed) == 1
            assert status["generation"] != servers[0].app.restart.generation
            assert "再起動後".encode() in request(gui, "GET", "/manage")[1]
            assert len(gui.app.store.list()) == 1

    monkeypatch.setattr(server, "make_server", capture_server)
    monkeypatch.setattr(run.Monitor, "run", monitor)
    assert cli_env.run("run", "--gui", "--gui-port", str(port), "--no-browser") == 0
    assert len(servers) == len(closed) == 2


def test_run_with_gui_reports_occupied_port(cli_env, capsys):
    baseline = register_scene(cli_env)
    use_camera(cli_env, baseline)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = str(busy.getsockname()[1])
        assert cli_env.run("run", "--gui", "--gui-port", port, "--no-browser") == 2
    assert "--gui-port" in capsys.readouterr().err


# --- 通知 ---


def test_early_topic_requires_main_topic(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("POOP_NTFY_EARLY_TOPIC", "watch")
    assert cli_env.run("test-notification") == 2
    assert "POOP_NTFY_TOPIC" in capsys.readouterr().err


def test_unsafe_ntfy_server_is_rejected(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("POOP_NTFY_TOPIC", "family")
    monkeypatch.setenv("POOP_NTFY_SERVER", "ftp://ntfy.invalid")
    assert cli_env.run("test-notification") == 2
    assert capsys.readouterr().err.strip()


def test_early_alert_test_needs_early_topic(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("POOP_NTFY_TOPIC", "family")
    assert cli_env.run("test-notification", "--early-alert") == 2
    assert "POOP_NTFY_EARLY_TOPIC" in capsys.readouterr().err


@pytest.mark.parametrize(("accepted", "code"), [(True, 0), (False, 2)])
def test_mac_test_notification_reports_result(cli_env, monkeypatch, capsys, accepted, code):
    created = []

    class Notifier:
        def __init__(self, enabled, pet_name=""):
            created.append(enabled)

        def send_test(self, early_alert=False):
            return accepted

    monkeypatch.setattr(context.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(context, "MacNotifier", Notifier)
    assert cli_env.run("test-notification") == code
    assert created == [True]
    out, err = capsys.readouterr()
    assert ("通知センター" in out) is accepted
    assert bool(err.strip()) is not accepted


# --- 監視の起動条件 ---


def test_detect_outside_requires_codex_and_registered_area(cli_env, monkeypatch, capsys):
    assert cli_env.run("run", "--detect-outside") == 2
    assert "--video-review" in capsys.readouterr().err
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)
    assert cli_env.run("run", "--codex", "--detect-outside") == 2
    assert "setup-roi --outside" in capsys.readouterr().err


def test_codex_requires_clips_and_login(cli_env, monkeypatch, capsys):
    (cli_env.path / "config.yaml").write_text(f"data_dir: {cli_env.root}\nclip_enabled: false\n")
    assert cli_env.run("run", "--codex") == 2
    assert "動画保存" in capsys.readouterr().err

    def missing(self):
        raise ValueError("Codex CLIをインストールしてください")

    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", missing)
    assert cli_env.run("codex-review") == 2
    assert "Codex CLI" in capsys.readouterr().err


def test_codex_review_checks_limit_and_reports_counts(cli_env, monkeypatch, capsys):
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)
    assert cli_env.run("codex-review", "--limit", "0") == 2
    assert "--limit" in capsys.readouterr().err
    register_scene(cli_env)
    assert cli_env.run("codex-review") == 0
    assert "自動判定の候補 0件、失敗 0件" in capsys.readouterr().out


def test_run_requires_registered_scene(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    assert cli_env.run("run", "--max-frames", "1") == 2
    err = capsys.readouterr().err
    assert "secret" not in err
    assert "setup-roi" in err


def test_run_requires_a_baseline_after_the_roi(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    cli_env.root.mkdir(parents=True)
    ROI(0, 0, 1, 1).save(cli_env.root / "roi.json")
    assert cli_env.run("run", "--max-frames", "1") == 2
    assert "capture-baseline" in capsys.readouterr().err


def test_run_explains_a_baseline_from_another_roi(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    ROI(0, 0, 0.5, 0.5).save(cli_env.root / "roi.json")
    assert cli_env.run("run", "--max-frames", "1") == 2
    err = capsys.readouterr().err
    assert "ROIが変わっています" in err
    assert "処理できませんでした" not in err


def test_run_with_activity_map_requires_floor(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    assert cli_env.run("run", "--activity-map", "--max-frames", "1") == 2
    assert "setup-activity-map" in capsys.readouterr().err


def test_run_with_floor_objects_requires_floor(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    assert cli_env.run("run", "--floor-objects", "--max-frames", "1") == 2
    assert "setup-activity-map" in capsys.readouterr().err


def test_run_with_presence_requires_floor(cli_env, capsys):
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    assert cli_env.run("run", "--presence", "--max-frames", "1") == 2
    assert "setup-activity-map" in capsys.readouterr().err


def test_check_camera_reports_audio(cli_env, capsys, monkeypatch):
    from poop_detector.experimental import vocal

    use_camera(cli_env, spot_scene()[0])
    monkeypatch.setattr(vocal, "probe_audio", lambda source: "aac")
    assert cli_env.run("check-camera", "--audio") == 0
    assert "音声: あり（aac）" in capsys.readouterr().out
    monkeypatch.setattr(vocal, "probe_audio", lambda source: None)
    assert cli_env.run("check-camera", "--audio") == 0
    assert "音声: 見つかりません" in capsys.readouterr().out
    assert cli_env.run("check-camera") == 0
    assert "音声" not in capsys.readouterr().out


def test_run_with_audio_starts_the_audio_recording(cli_env, monkeypatch):
    from contextlib import nullcontext

    from poop_detector.commands import run

    write_config(cli_env, "clips: {enabled: false}\nfeatures: {audio: true}\n")
    use_camera(cli_env, register_scene(cli_env))
    started = []

    def audio_recording(context, source, notifier, paused=None):
        # お出かけの間は鳴き声を記録しないよう、状態を確かめる関数を渡す。
        assert paused is not None
        assert paused() is False
        started.append(source)
        return nullcontext()

    monkeypatch.setattr(run, "audio_recording", audio_recording)
    monkeypatch.setattr(run.Monitor, "run", lambda self, max_frames: 0)
    assert cli_env.run("run", "--max-frames", "1") == 0
    assert len(started) == 1


def test_setup_vocal_model_uses_the_models_folder(cli_env, monkeypatch, capsys):
    from poop_detector.experimental import vocal_model

    seen = []
    monkeypatch.setattr(
        vocal_model, "setup_vocal_model", lambda directory: seen.append(directory) or directory
    )
    assert cli_env.run("setup-vocal-model") == 0
    assert seen == [cli_env.root / "models" / "yamnet"]
    assert "鳴き声のモデルを確認しました" in capsys.readouterr().out


def test_run_with_audio_model_needs_the_model(cli_env, capsys):
    write_config(
        cli_env, "clips: {enabled: false}\nfeatures: {audio: true}\naudio: {model: true}\n"
    )
    use_camera(cli_env, register_scene(cli_env))
    assert cli_env.run("run", "--max-frames", "1") == 2
    assert "setup-vocal-model" in capsys.readouterr().err


# --- 犬検出モデル ---


def test_setup_dog_model_reports_saved_directory(cli_env, monkeypatch, capsys):
    monkeypatch.setattr("poop_detector.features.dog.setup_model", lambda directory: directory)
    assert cli_env.run("setup-dog-model") == 0
    assert "dog-yolox" in capsys.readouterr().out


def test_check_dog_validates_input_and_prints_measurements(cli_env, monkeypatch, capsys):
    import cv2

    class Detector:
        def __init__(self, directory, confidence):
            pass

        def predict(self, frame):
            return [[1, 2, 3, 4]]

    monkeypatch.setattr("poop_detector.features.dog.DogDetector", Detector)
    image = cli_env.path / "dog.png"
    cv2.imwrite(str(image), spot_scene()[1])
    assert cli_env.run("check-dog", "--image", str(image), "--repeat", "0") == 2
    assert cli_env.run("check-dog", "--image", str(cli_env.path / "none.png")) == 2
    capsys.readouterr()
    assert cli_env.run("check-dog", "--image", str(image), "--repeat", "2") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dog_boxes"] == [[1, 2, 3, 4]]
    assert result["mean_inference_ms"] >= 0
    # 管理 › 判定器とモデルに出すため、結果を保存する（画像の場所は入れない）。
    saved = (cli_env.root / "models" / "dog-yolox" / "check-dog.json").read_text()
    assert '"repeat": 2' in saved
    assert "dog.png" not in saved


# --- 設定ファイルの機能（features）とフラグ ---


def write_config(env, text):
    (env.path / "config.yaml").write_text(f"data_dir: {env.root}\n{text}")


def test_features_in_config_work_without_flags(cli_env, capsys):
    """普段の起動は run だけで、機能は設定ファイルで有効にできる。"""
    write_config(cli_env, "features: {detect_outside: true}\n")
    assert cli_env.run("run") == 2
    err = capsys.readouterr().err
    assert "features.detect_outside" in err
    assert "features.video_review / --video-review" in err

    write_config(cli_env, "features: {activity_map: true}\n")
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    assert cli_env.run("run", "--max-frames", "1") == 2
    assert "setup-activity-map" in capsys.readouterr().err


def test_codex_in_config_needs_clip_recording(cli_env, capsys):
    write_config(cli_env, "features: {codex: true}\nclips: {enabled: false}\n")
    assert cli_env.run("run") == 2
    assert "clips.enabled" in capsys.readouterr().err


def test_flags_still_enable_features_on_top_of_the_config(cli_env, monkeypatch, capsys):
    """既存の起動コマンド（フラグ）は、設定で無効でもそのまま使える。"""
    write_config(cli_env, "features: {codex: false}\n")
    monkeypatch.setattr("poop_detector.video.codex_cli.CodexCliJudge.check", lambda self: None)
    assert cli_env.run("run", "--codex", "--detect-outside") == 2
    assert "setup-roi --outside" in capsys.readouterr().err


def test_run_logs_enabled_features(cli_env, caplog):
    write_config(cli_env, "features: {early_alert: true}\nclips: {enabled: false}\n")
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    with caplog.at_level("INFO", logger="poop_detector.commands.run"):
        assert cli_env.run("run", "--max-frames", "1") == 0
    assert "有効な機能: 見守り通知、通知" in caplog.text


def test_track_tray_in_config_applies_to_capture_baseline(cli_env, capsys):
    write_config(cli_env, "features: {track_tray: true}\n")
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    # トレーの縁がない画像なので、--track-tray を付けたときと同じく登録を断る。
    assert cli_env.run("capture-baseline", "--replace") == 2
    assert capsys.readouterr().err.strip()


def test_config_errors_are_shown_as_written(cli_env, capsys):
    write_config(cli_env, "clips: {before_seconds: 999}\n")
    assert cli_env.run("events") == 2
    err = capsys.readouterr().err
    assert "clips.before_seconds は0〜300 の数" in err
    assert "処理できませんでした" not in err


def test_show_config_prints_effective_settings(cli_env, capsys):
    write_config(cli_env, "features: {codex: true}\ndog: {enabled: true}\n")
    assert cli_env.run("show-config") == 0
    out = capsys.readouterr().out
    assert out.startswith("# 有効な機能: 動画保存、犬の検出、動画の自動判定、通知")
    data = yaml.safe_load(out)
    assert data["features"]["video_review"] is True
    assert data["camera"]["fps"] == 3.0
    assert data["data_dir"] == str(cli_env.root)


def test_run_switches_tray_in_the_same_camera_session(cli_env, monkeypatch, capsys):
    from poop_detector.commands import run

    baseline = register_scene(cli_env)
    use_camera(cli_env, baseline)
    write_config(cli_env, "camera: {fps: 100}\nclips: {enabled: false}\n")
    registration = TrayRegistration(cli_env.root)
    new_roi = ROI(0.2, 0.2, 0.6, 0.6)
    path = cli_env.path / "new-roi.json"
    new_roi.save(path)
    new_baseline = baseline.copy()
    new_baseline[55:75, 55:75] = 20

    class CameraSession(StillCamera):
        count = 0

        def __init__(self, camera, on_frame):
            self.on_frame = on_frame

        def wait_ready(self, timeout):
            return True

        def read(self):
            self.count += 1
            if self.count == 1:
                registration.begin()
            elif self.count == 3:
                assert registration.status()["phase"] == "paused"
                registration.apply(ROI.load(path))
            frame = new_baseline.copy()
            self.on_frame(frame, self.generation)
            return frame

    from poop_detector.detection.monitoring import Monitor
    from poop_detector.features.watchdog import CameraWatchdogExtension

    assembled = []
    build = run.standard_extensions

    def assemble(roi, baseline, *args, **kwargs):
        extensions = build(roi, baseline, *args, **kwargs)
        assembled.append((roi, baseline.shape, [type(ext) for ext in extensions]))
        return extensions

    monkeypatch.setattr(run, "standard_extensions", assemble)
    replaced = []
    original = Monitor.replace_scene

    def replace_scene(self, roi, baseline, tracker, extensions):
        replaced.append([type(extension) for extension in extensions])
        original(self, roi, baseline, tracker, extensions)

    monkeypatch.setattr(Monitor, "replace_scene", replace_scene)
    monkeypatch.setattr(run, "LatestCamera", CameraSession)
    assert cli_env.run("run", "--early-alert", "--max-frames", "8") == 0
    # トレーを交換しても、カメラの見張りは続ける。
    from poop_detector.features.digest import SnapshotExtension
    from poop_detector.features.monitoring import EarlyAlertExtension
    from poop_detector.features.sheet_wear import SheetWearExtension

    assert len(assembled) == 2
    assert assembled[0][0] != new_roi
    assert assembled[1] == (
        new_roi,
        new_roi.crop(new_baseline).shape,
        [SnapshotExtension, SheetWearExtension, EarlyAlertExtension],
    )
    assert assembled[0][2] == assembled[1][2]
    assert replaced == [
        [SnapshotExtension, SheetWearExtension, EarlyAlertExtension, CameraWatchdogExtension]
    ]
    assert cli_env.run("tray-registration", "status") == 0
    assert "反映しました" in capsys.readouterr().out
    context_after = context.CommandContext(Config(data_dir=str(cli_env.root)))
    roi, image = context_after.scene.load()
    assert roi == new_roi
    assert (image == new_roi.crop(new_baseline)).all()
    assert Store(cli_env.root).list() == []


@pytest.mark.parametrize("enabled", [True, False])
def test_run_watches_the_camera_and_marks_a_clean_stop(cli_env, monkeypatch, enabled):
    """監視は、カメラの見張り（#91）を拡張として差し込み、終了したことを GUI の見張りへ残す。"""
    from poop_detector.capture.live_preview import LivePreview
    from poop_detector.commands import run
    from poop_detector.features.digest import SnapshotExtension
    from poop_detector.features.sheet_wear import SheetWearExtension
    from poop_detector.features.watchdog import CameraWatchdogExtension

    write_config(
        cli_env, f"clips: {{enabled: false}}\nwatchdog: {{enabled: {str(enabled).lower()}}}\n"
    )
    use_camera(cli_env, register_scene(cli_env))
    seen = []

    def monitor(self, max_frames):
        seen.append([type(extension) for extension in self.extensions])
        LivePreview(cli_env.root).pulse(True)

    monkeypatch.setattr(run.Monitor, "run", monitor)
    assert cli_env.run("run", "--max-frames", "1") == 0
    assert seen == [
        [SnapshotExtension, SheetWearExtension, CameraWatchdogExtension]
        if enabled
        else [SnapshotExtension, SheetWearExtension]
    ]
    assert LivePreview(cli_env.root).monitor_heartbeat()[0] == "stopped"


def test_gui_command_watches_the_monitor(cli_env, monkeypatch):
    from poop_detector.gui import server

    checks = []
    monkeypatch.setattr(
        "poop_detector.features.watchdog.MonitorWatchdog.check", lambda self: checks.append(1)
    )
    monkeypatch.setattr(server, "serve", lambda *args, **kwargs: None)
    assert cli_env.run("gui", "--no-browser") == 0
    assert checks


def test_tray_exchange_pauses_recording_until_the_new_scene_is_installed():
    from unittest.mock import Mock

    from poop_detector.commands.run import _TrayExchange
    from poop_detector.detection.scene import scene_signature
    from poop_detector.features.tray_registration import TrayScene

    registration = Mock()
    registration.status.side_effect = [{"phase": "apply"}, {"phase": "applied"}]
    frame, _ = spot_scene()
    scene = TrayScene(ROI(0, 0, 1, 1), frame, None)
    registration.poll.return_value = scene
    collector = Mock()
    engine = Mock()
    operations = Mock()
    operations.attach_mock(collector.set_maintenance, "maintenance")
    operations.attach_mock(engine.replace_scene, "replace_scene")
    scenes = {}
    exchange = _TrayExchange(registration, scenes, lambda scene: [], collector, track_tray=False)

    assert exchange.before_align(engine, frame) is False

    assert [call[0] for call in operations.mock_calls] == [
        "maintenance",
        "replace_scene",
        "maintenance",
    ]
    assert collector.set_maintenance.call_args_list[0].args == (True,)
    assert collector.set_maintenance.call_args_list[1].args == (False,)
    assert scenes[scene_signature(frame, scene.roi)] is scene


def test_tray_exchange_interrupts_sleep_recording_when_the_scene_is_replaced():
    """交換中は拡張にフレームが届かないので、再開時に睡眠の静止の連続を切る。"""
    from unittest.mock import Mock

    from poop_detector.commands.run import _TrayExchange
    from poop_detector.features.tray_registration import TrayScene

    registration = Mock()
    registration.status.side_effect = [{"phase": "apply"}, {"phase": "applied"}]
    frame, _ = spot_scene()
    registration.poll.return_value = TrayScene(ROI(0, 0, 1, 1), frame, None)
    sleep = Mock()
    exchange = _TrayExchange(registration, {}, lambda scene: [], None, False, sleep)

    exchange.before_align(Mock(), frame)

    sleep.interrupt.assert_called_once_with()


def test_run_with_sleep_builds_a_recorder_and_closes_it(cli_env, monkeypatch):
    """--sleep は犬の検出を補って睡眠の記録を作り、監視が終わったら必ず閉じる。"""
    from poop_detector.commands import run
    from poop_detector.features.monitoring import SleepExtension
    from poop_detector.features.sleep import SleepRecorder

    class Detector:
        def __init__(self, directory, confidence):
            pass

        def predict(self, frame):
            return []

    monkeypatch.setattr("poop_detector.features.dog.DogDetector", Detector)
    write_config(cli_env, "clips: {enabled: false}\nwatchdog: {enabled: false}\n")
    use_camera(cli_env, register_scene(cli_env))
    closed = []
    original = SleepRecorder.close
    monkeypatch.setattr(
        SleepRecorder, "close", lambda self, stamp=None: (closed.append(1), original(self, stamp))
    )
    seen = []

    def monitor(self, max_frames):
        seen.append([type(extension) for extension in self.extensions])

    monkeypatch.setattr(run.Monitor, "run", monitor)
    assert cli_env.run("run", "--sleep", "--max-frames", "1") == 0
    assert SleepExtension in seen[0]
    assert closed == [1]
    assert (cli_env.root / "events.sqlite3").exists()


def test_gui_background_tasks_close_in_reverse_order_on_failure(monkeypatch, tmp_path):
    from contextlib import contextmanager

    names = (
        "monitor_watchdog",
        "trend_watch",
        "floor_judge_watch",
        "digest_summary_watch",
        "away_reminder_watch",
        "night_watch",
    )
    events = []

    @contextmanager
    def watch(name):
        events.append(("開始", name))
        try:
            yield
        finally:
            events.append(("終了", name))

    for name in names:
        monkeypatch.setattr(context, name, lambda *args, name=name: watch(name))

    command_context = context.CommandContext(Config(data_dir=str(tmp_path)))
    with (
        pytest.raises(RuntimeError, match="GUI 起動失敗"),
        context.gui_background_tasks(command_context, None),
    ):
        raise RuntimeError("GUI 起動失敗")

    assert events == [("開始", name) for name in names] + [
        ("終了", name) for name in reversed(names)
    ]


@pytest.mark.parametrize(
    ("enabled", "has_judge", "raises"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_video_review_requires_a_collector_only_when_starting(tmp_path, enabled, has_judge, raises):
    from contextlib import ExitStack, nullcontext

    from poop_detector.commands.run import _start_video_review
    from poop_detector.features.tray_registration import TrayScene

    command_context = context.CommandContext(
        Config(data_dir=str(tmp_path), video_review_enabled=enabled)
    )
    frame, _ = spot_scene()
    scene = TrayScene(ROI(0, 0, 1, 1), frame, None)
    judge = object() if has_judge else None
    expected = (
        pytest.raises(context.CommandError, match=r"clips\.enabled") if raises else nullcontext()
    )

    with ExitStack() as stack, expected:
        _start_video_review(
            stack,
            command_context,
            "config.yaml",
            object(),
            None,
            judge,
            initial=scene,
            scenes={},
            outside_roi=None,
        )
