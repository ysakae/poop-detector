"""シートの交換どき（#269）の、汚れの積み重なりの記録と通知を検証する。"""

from datetime import UTC, datetime, timedelta

import cv2
import numpy as np
import pytest
from support import FrameSource, SilentNotifier, spot_scene

from poop_detector.config import Config, ConfigError
from poop_detector.detection.difference import IncrementalDetector, Observation
from poop_detector.detection.monitoring import FrameView, Monitor, MonitorExtension
from poop_detector.detection.roi import ROI
from poop_detector.detection.scene import scene_signature
from poop_detector.features.sheet_wear import SheetWearExtension
from poop_detector.notifications import ToiletNotifier
from poop_detector.records.care import CareEntry, save_entry
from poop_detector.records.database import events_database
from poop_detector.records.events import Store
from poop_detector.records.sheet_wear import SheetWear, SheetWearLog

EMPTY, STAIN = spot_scene()


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class SheetNotifier:
    """交換どきの通知を覚える偽の通知先。"""

    def __init__(self, accept=True):
        self.accept = accept
        self.due = []

    def send(self, *, clip_id=None, detected_at=None):
        return False

    def send_sheet_due(self, events, ratio):
        self.due.append((events, ratio))
        return self.accept


class Messages(ToiletNotifier):
    def __init__(self):
        super().__init__(True, "ポチ")
        self.messages = []

    def _deliver(self, message, *, early_alert, path=""):
        self.messages.append((message, path))
        return True


def log(tmp_path):
    return SheetWearLog(events_database(tmp_path))


def candidate(tmp_path, label=None, **details):
    """差分検知の候補を1件足し、label があれば目視の判定も付ける。"""
    store = Store(tmp_path)
    event_id = store.record(EMPTY, 0.1, None, 1.0)
    if label is not None:
        store.classify(event_id, label, **details)
    return event_id


def view(frame=STAIN):
    return FrameView(frame, frame, frame, None, Observation("candidate", 0.1), 0.0)


def stained(count):
    """count 個の暗い四角を置いた画像（汚れが積み重なったシートの代わり）。"""
    frame = EMPTY.copy()
    for index in range(count):
        x = 10 + (index % 5) * 38
        y = 10 + (index // 5) * 38
        cv2.rectangle(frame, (x, y), (x + 25, y + 25), (30, 30, 30), -1)
    return frame


# --- 汚れの割合 ---


def test_wear_ratio_measures_the_stain_area_of_the_reference():
    detector = IncrementalDetector(EMPTY)
    assert detector.wear_ratio() == 0.0
    detector.accept(STAIN)
    # 21×21 の四角が 200×200 の画像に占める割合（ぼかしで少し変わる）。
    assert detector.wear_ratio() == pytest.approx(21 * 21 / 200**2, rel=0.3)


def test_wear_ratio_counts_only_the_valid_mask():
    detector = IncrementalDetector(EMPTY)
    detector.accept(STAIN)
    mask = np.zeros(EMPTY.shape[:2], np.uint8)
    mask[:, :100] = 255
    # 四角は左半分に収まるので、分母が半分になった分だけ割合が倍になる。
    assert detector.wear_ratio(mask) == pytest.approx(2 * detector.wear_ratio(), rel=0.1)


# --- 台帳 ---


def test_status_is_empty_before_any_record(tmp_path):
    status = log(tmp_path).status()
    assert status == SheetWear(since=None, events=0, ratio=0.0, notified=False)
    assert not status.measured


def test_status_counts_events_and_keeps_latest_ratio(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.12, "settled")
    candidate(tmp_path)
    sheet.record("scene", 0.12, "event")
    candidate(tmp_path)
    sheet.record("scene", 0.05, "event")
    sheet.record("scene", 0.10, "settled")
    status = sheet.status()
    # 割合は、直近の STEADY_WINDOW の間でいちばん低い値（増えた分は続くまで使わない）。
    assert (status.events, status.ratio, status.notified) == (2, 0.05, False)
    assert status.measured


START = datetime(2026, 11, 28, 22, 56, tzinfo=UTC)


def measure(sheet, minutes, ratio, kind="settled"):
    """交換（START）から minutes 分後に測った割合を残す。"""
    with sheet.database.connect() as db:
        db.execute(
            "INSERT INTO sheet_wear (at, scene_signature, kind, ratio) VALUES (?, ?, ?, ?)",
            ((START + timedelta(minutes=minutes)).isoformat(), "scene", kind, ratio),
        )


def changed_sheet(tmp_path):
    database = events_database(tmp_path)
    save_entry(database, CareEntry("", START, "sheet", "家族", ""))
    return SheetWearLog(database)


def test_brief_spike_after_sheet_change_is_not_wear(tmp_path):
    # 実際の記録（11/29）：交換直後は 0.008 で、43分後に朝の光で一時的に 0.74 になり、すぐ戻った。
    sheet = changed_sheet(tmp_path)
    measure(sheet, 5, 0.008)
    measure(sheet, 37, 0.128)
    measure(sheet, 43, 0.737)
    status = sheet.status()
    assert status.ratio == 0.008
    assert not status.due(0, 0.3)
    measure(sheet, 43.1, 0.039)
    measure(sheet, 46, 0.335)
    measure(sheet, 50, 0.605)
    # 窓の始まり（20分）に効いていたのは 5分の 0.008。
    assert sheet.status().ratio == 0.008
    measure(sheet, 80, 0.041)
    assert sheet.status().ratio == 0.041


def test_spike_right_after_sheet_change_counts_from_zero(tmp_path):
    # 交換の時点の汚れは 0 とみなすので、交換から STEADY_WINDOW の間は割合で知らせない。
    sheet = changed_sheet(tmp_path)
    measure(sheet, 10, 0.6)
    measure(sheet, 25, 0.6)
    assert sheet.status().ratio == 0.0


def test_wear_that_lasts_the_steady_window_counts(tmp_path):
    sheet = changed_sheet(tmp_path)
    measure(sheet, 5, 0.01)
    measure(sheet, 60, 0.32, "event")
    measure(sheet, 75, 0.35)
    assert sheet.status().ratio == 0.01
    measure(sheet, 91, 0.34)
    # 60分から91分まで（STEADY_WINDOW の30分を超えて）0.32 以上が続いた。
    assert sheet.status().ratio == 0.32
    assert sheet.status().due(0, 0.3)


def test_sparse_measurements_use_the_value_in_effect_at_window_start(tmp_path):
    # 2時間測らなかった後の跳ね上がりも、窓の始まりに効いていた値（2時間前の値）と比べる。
    sheet = changed_sheet(tmp_path)
    measure(sheet, 5, 0.02)
    measure(sheet, 125, 0.7)
    assert sheet.status().ratio == 0.02


def test_drying_lowers_the_ratio_at_once(tmp_path):
    sheet = changed_sheet(tmp_path)
    measure(sheet, 5, 0.01)
    measure(sheet, 60, 0.32)
    measure(sheet, 100, 0.33)
    measure(sheet, 101, 0.2)
    assert sheet.status().ratio == 0.2


def test_status_skips_candidates_labeled_false(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    candidate(tmp_path, "false")
    candidate(tmp_path, "false")
    candidate(tmp_path, "urine")
    sheet.record("scene", 0.05, "event")
    assert sheet.status().events == 1


def test_status_counts_confirmed_records_without_candidates(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    now = datetime.now(UTC).isoformat()
    Store(tmp_path).add_excretion("feces", now, location="tray")
    Store(tmp_path).add_excretion("urine", now)
    assert sheet.status().events == 2


def confirm(tmp_path, *records):
    """(種類, 秒) の確定記録を足し、シートの使用の回数を返す。"""
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    base = datetime.now(UTC)
    for kind, seconds in records:
        at = (base + timedelta(seconds=seconds)).isoformat()
        Store(tmp_path).add_excretion(kind, at, location="tray")
    return sheet.status().events


@pytest.mark.parametrize(
    ("records", "events"),
    [
        # 動画と差分検知から別々に確定した、同じ排泄。
        ([("urine", 1), ("urine", 3)], 1),
        ([("urine", 3), ("urine", 1)], 1),
        ([("urine", 1), ("urine", 31)], 1),
        ([("urine", 1), ("urine", 32)], 2),
        # 種類が違えば別の排泄。「両方」と「種類不明」は、どちらとも重なりうる。
        ([("urine", 1), ("feces", 3)], 2),
        ([("urine", 1), ("both", 3), ("feces", 5)], 1),
        ([("unspecified", 1), ("feces", 3)], 1),
        # 30秒は最初の記録から測り、続けてつながない。
        ([("urine", 1), ("urine", 21), ("urine", 41)], 2),
    ],
)
def test_status_counts_records_of_the_same_excretion_once(tmp_path, records, events):
    assert confirm(tmp_path, *records) == events


def test_unlabeled_candidates_near_a_record_still_count(tmp_path):
    # 種類の分からない候補は、確定した記録と同じ排泄か決められない。
    assert confirm(tmp_path, ("urine", 1)) == 1
    candidate(tmp_path)
    assert log(tmp_path).status().events == 2


def test_status_skips_records_outside_the_tray(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    now = datetime.now(UTC).isoformat()
    Store(tmp_path).add_excretion("feces", now, location="outside")
    Store(tmp_path).add_excretion("urine", now, location="outside_pen")
    assert sheet.status().events == 0


def test_status_keeps_unlabeled_and_pending_candidates(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    candidate(tmp_path)
    candidate(tmp_path, "unknown")
    assert sheet.status().events == 2


def test_status_counts_only_after_the_sheet_change(tmp_path):
    database = events_database(tmp_path)
    sheet = SheetWearLog(database)
    sheet.record("scene", 0.01, "settled")
    candidate(tmp_path)
    changed = datetime.now(UTC)
    save_entry(database, CareEntry("", changed, "sheet", "家族", ""))
    candidate(tmp_path)
    # 交換より前に始まった記録は、あとで付けても数えない。
    Store(tmp_path).add_excretion("feces", "2020-01-01T00:00:00+00:00")
    assert sheet.status().events == 1


def test_counting_sql_follows_the_record_locations_and_start():
    from poop_detector.records import sheet_wear
    from poop_detector.records.events import EXCRETION_LOCATIONS, OUTSIDE_PEN

    outside = sorted({*EXCRETION_LOCATIONS, OUTSIDE_PEN} - {"tray"})
    assert "NOT IN (" + ",".join(f"'{name}'" for name in outside) + ")" in sheet_wear._COUNTED_SQL
    assert Store.RECORD_START in sheet_wear._COUNTED_SQL


def test_status_ignores_records_before_the_first_measurement(tmp_path):
    candidate(tmp_path)
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    assert sheet.status().events == 0


def test_legacy_auto_reset_keeps_events_and_notification(tmp_path):
    sheet = log(tmp_path)
    sheet.record("scene", 0.01, "settled")
    candidate(tmp_path)
    sheet.record("scene", 0.2, "event")
    sheet.mark_notified()
    # 旧バージョンが残した自動リセットは割合の測定値を持たない。
    with sheet.database.connect() as db:
        db.execute(
            "INSERT INTO sheet_wear (at, scene_signature, kind, source) VALUES (?, ?, ?, ?)",
            (datetime.now(UTC).isoformat(), "scene", "reset", "auto"),
        )
    status = sheet.status()
    assert (status.events, status.ratio, status.notified) == (1, 0.0, True)
    assert status.since is None


def test_changing_the_scene_keeps_events_and_uses_latest_ratio(tmp_path):
    sheet = log(tmp_path)
    sheet.record("old", 0.2, "settled")
    candidate(tmp_path)
    sheet.record("old", 0.2, "event")
    candidate(tmp_path)
    sheet.record("new", 0.01, "event")
    status = sheet.status()
    assert (status.events, status.ratio) == (2, 0.01)


def test_sheet_change_in_care_records_resets(tmp_path):
    database = events_database(tmp_path)
    sheet = SheetWearLog(database)
    candidate(tmp_path)
    sheet.record("scene", 0.2, "event")
    later = datetime.now(UTC)
    save_entry(database, CareEntry("", later, "sheet", "家族", ""))
    status = sheet.status()
    assert (status.events, status.ratio) == (0, 0.0)
    assert status.since == later


def test_due_by_events_or_ratio_and_zero_disables():
    status = SheetWear(since=None, events=6, ratio=0.1, notified=False)
    assert status.due(6, 0.3)
    assert not status.due(7, 0.3)
    assert status.due(0, 0.1)
    assert not status.due(0, 0)


# --- 拡張 ---


def extension(tmp_path, notifier, **settings):
    config = Config(data_dir=str(tmp_path), **settings)
    sheet = log(tmp_path)
    return SheetWearExtension(sheet, "scene", config, notifier), sheet


def test_extension_notifies_once_when_due(tmp_path):
    notifier = SheetNotifier()
    ext, sheet = extension(tmp_path, notifier, sheet_max_events=2, sheet_max_ratio=0)
    detector = IncrementalDetector(EMPTY)
    ext.on_reference(view(EMPTY), detector, "settled")
    for count in (1, 2, 3):
        candidate(tmp_path)
        detector.accept(stained(count))
        ext.on_reference(view(stained(count)), detector, "event")
    assert len(notifier.due) == 1
    assert notifier.due[0][0] == 2
    assert sheet.status().notified


def test_extension_retries_when_notification_fails(tmp_path):
    notifier = SheetNotifier(accept=False)
    ext, sheet = extension(tmp_path, notifier, sheet_max_events=1, sheet_max_ratio=0)
    detector = IncrementalDetector(EMPTY)
    ext.on_reference(view(EMPTY), detector, "settled")
    candidate(tmp_path)
    detector.accept(STAIN)
    ext.on_reference(view(), detector, "event")
    ext.on_reference(view(), detector, "settled")
    assert len(notifier.due) == 2
    assert not sheet.status().notified


def test_settling_below_one_percent_preserves_event_count(tmp_path):
    notifier = SheetNotifier()
    ext, sheet = extension(tmp_path, notifier)
    detector = IncrementalDetector(EMPTY)
    # 窓の中でいちばん低い値を使うので、最初の測定は後の値より高くしておく。
    sheet.record("scene", 0.5, "settled")
    candidate(tmp_path)
    detector.accept(STAIN)
    ext.on_reference(view(), detector, "event")
    faint_stain = EMPTY.copy()
    cv2.rectangle(faint_stain, (10, 10), (20, 20), (30, 30, 30), -1)
    detector.accept(faint_stain)
    ratio = detector.wear_ratio()
    assert 0 < ratio <= 0.01
    ext.on_reference(view(faint_stain), detector, "settled")
    status = sheet.status()
    assert (status.events, status.ratio) == (1, ratio)
    assert status.since is None


def test_disabled_setting_builds_no_extension(tmp_path):
    from poop_detector.features.monitoring import standard_extensions

    config = Config(data_dir=str(tmp_path), sheet_enabled=False)
    roi = ROI(0, 0, 1, 1)
    built = standard_extensions(roi, EMPTY, config, SheetNotifier(), Clock())
    assert not any(isinstance(item, SheetWearExtension) for item in built)
    enabled = standard_extensions(
        roi, EMPTY, Config(data_dir=str(tmp_path)), SheetNotifier(), Clock()
    )
    sheet = next(item for item in enabled if isinstance(item, SheetWearExtension))
    assert sheet.signature == scene_signature(EMPTY, roi)


# --- 監視ループの呼び出し口 ---


class References(MonitorExtension):
    def __init__(self):
        self.calls = []

    def on_reference(self, view, detector, reason):
        self.calls.append((reason, detector.reference_image is not None))


def test_monitor_tells_extensions_after_each_reference_update(tmp_path):
    recorder = References()
    config = Config(
        data_dir=str(tmp_path), fps=100, verify_seconds=0.01, clear_seconds=0.01, clip_enabled=False
    )
    camera = FrameSource(EMPTY, STAIN, STAIN, STAIN, STAIN, EMPTY, EMPTY, EMPTY, EMPTY)
    engine = Monitor(
        camera,
        ROI(0, 0, 1, 1),
        EMPTY,
        config,
        SilentNotifier(),
        extensions=[recorder],
        clock=Clock(),
    )
    engine.run(len(camera.frames))
    assert [reason for reason, _ in recorder.calls] == ["event", "settled"]


# --- 通知の文面と設定 ---


def test_sheet_due_message_mentions_count_and_ratio():
    notifier = Messages()
    assert notifier.send_sheet_due(6, 0.234)
    message, path = notifier.messages[0]
    assert "ポチのトイレ" in message
    assert "うんち・おしっこが計6回" in message
    assert "23%" in message
    assert path == "/"


def test_sheet_due_message_without_events():
    notifier = Messages()
    notifier.send_sheet_due(0, 0.4)
    assert "うんち・おしっこ" not in notifier.messages[0][0]


def test_sheet_settings_have_defaults_and_ranges():
    config = Config()
    assert (config.sheet_enabled, config.sheet_max_events, config.sheet_max_ratio) == (
        True,
        6,
        0.3,
    )
    with pytest.raises(ConfigError, match=r"sheet\.max_events"):
        Config(sheet_max_events=-1)
    with pytest.raises(ConfigError, match=r"sheet\.max_ratio"):
        Config(sheet_max_ratio=1.5)


# --- ホーム ---


def test_home_shows_sheet_wear_after_monitoring(gui):
    from support import exchange, login

    server, store, _ = gui
    cookie = login(server, role="member")
    _, _, body = exchange(server, "GET", "/", headers=cookie, auth=False)
    assert "シートの使用" not in body.decode()
    sheet = SheetWearLog(store.database)
    sheet.record("scene", 0.12, "settled")
    for _ in range(6):
        candidate(store.root)
        sheet.record("scene", 0.12, "event")
    _, _, body = exchange(server, "GET", "/", headers=cookie, auth=False)
    html = body.decode()
    assert "シートの使用" in html
    assert (
        "うんち・おしっこが計6回（未確認の差分検知を含む。ほかの動画は確定すると数えます）" in html
    )
    assert "汚れは12%" in html
    assert "そろそろ交換どきです" in html


def rows_of_status(sheet, monkeypatch):
    """status が SQLite から Python に受け取った行の数。"""
    import sqlite3

    rows = []
    make_row = sqlite3.Row

    def counting(cursor, row):
        rows.append(row)
        return make_row(cursor, row)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "Row", counting)
        status = sheet.status()
    return status, len(rows)


@pytest.mark.parametrize("changed", [True, False])
def test_status_reads_only_recent_measurements(tmp_path, monkeypatch, changed):
    # ホームは画面を開くたびに数えるので、1年分（1万行余り）の測定を全件受け取らない。
    sheet = changed_sheet(tmp_path) if changed else log(tmp_path)
    with sheet.database.connect() as db:
        db.executemany(
            "INSERT INTO sheet_wear (at, scene_signature, kind, ratio) VALUES (?, ?, ?, ?)",
            [
                ((START - timedelta(minutes=i)).isoformat(), "scene", "settled", 0.5)
                for i in range(20000, 0, -1)
            ],
        )
    measure(sheet, 5, 0.02)
    measure(sheet, 60, 0.3)
    measure(sheet, 95, 0.31)

    status, rows = rows_of_status(sheet, monkeypatch)

    assert status.ratio == 0.3
    assert status.measured
    assert rows < 10
