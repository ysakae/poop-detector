"""YAMLの動作設定と、.envで管理する接続情報。"""

import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values

from .errors import UserError
from .video.clip_storage import DEFAULT_DISK_MIB
from .web_address import (
    DEFAULT_PORT,
    DEFAULT_TRUSTED_PROXIES,
    LOCAL_HOST,
    valid_listen_host,
    valid_proxies,
    valid_public_url,
)

CONNECTION_KEYS = ("POOP_RTSP_URL", "POOP_NTFY_TOPIC", "POOP_NTFY_EARLY_TOPIC", "POOP_NTFY_SERVER")
REVIEW_PROVIDERS = ("codex", "claude", "gemini", "gemini-api")
_REVIEW_PROVIDER_NAMES = "、".join(REVIEW_PROVIDERS)
PET_NAME_MAX_LENGTH = 32
# 以前の GUI のデザインテーマ。デザインを1つにしたので使わないが、書いてある設定ファイルは受け付ける。
THEME_NAMES = ("professional", "dog")
logger = logging.getLogger(__name__)


def valid_review_model(value: str) -> bool:
    # Claude Code CLI は長いコンテキストを指定するモデル名に [1m] を付ける。
    return value == "" or (
        len(value) <= 128 and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[1m\])?", value))
    )


def _fallback_entry(entry: str) -> tuple[str, str]:
    """review.fallback の1項目（「判定器」か「判定器:モデル」）を判定器とモデルに分ける。"""
    provider, _, model = entry.partition(":")
    return provider.strip(), model.strip()


def _valid_fallback_entry(entry: str) -> bool:
    provider, model = _fallback_entry(entry)
    if provider not in REVIEW_PROVIDERS:
        return False
    # 「claude:」のようにコロンの後ろが空のものは、書き損じとして断る。
    return valid_review_model(model) and (model != "" or ":" not in entry)


def load_connection_settings() -> dict[str, str]:
    return load_secret_settings(CONNECTION_KEYS)


def load_secret_settings(keys: tuple[str, ...]) -> dict[str, str]:
    path = Path(".env")
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig") if path.is_file() else {}
    return {key: os.environ.get(key, values.get(key) or "") for key in keys}


def validated_pet_name(value: Any) -> str:
    """通知文と画面に埋め込む名前を検証し、前後の空白を除いて返す。"""
    if not isinstance(value, str):
        raise ValueError("pet_nameは文字列で指定してください")
    name = value.strip()
    if len(name) > PET_NAME_MAX_LENGTH:
        raise ValueError(f"pet_nameは{PET_NAME_MAX_LENGTH}文字以内にしてください")
    # 改行などの制御文字は通知や画面の表示を崩すため受け付けない。
    if any(unicodedata.category(char).startswith("C") for char in name):
        raise ValueError("pet_nameに改行などの制御文字は使えません")
    return name


def validate_timezone(value: Any) -> None:
    """空ならマシンの設定を使う。値があれば IANA のタイムゾーン名か確かめる。"""
    if not isinstance(value, str):
        raise ValueError("timezoneはAsia/TokyoなどのIANAタイムゾーン名で指定してください")
    if not value:
        return
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("timezoneはAsia/TokyoなどのIANAタイムゾーン名で指定してください") from None


def apply_timezone(name: str) -> None:
    """プロセスのローカル時刻を指定のタイムゾーンにする。空なら変更しない。"""
    if not name:
        return
    validate_timezone(name)
    os.environ["TZ"] = name
    time.tzset()
    # zoneinfo と OS のタイムゾーン情報が食い違うと、tzset は黙って UTC になる。
    # 反映後の時差が zoneinfo の値と一致するか確かめ、違えば起動を止める。
    now = datetime.now(UTC)
    if now.astimezone().utcoffset() != now.astimezone(ZoneInfo(name)).utcoffset():
        raise ConfigError(f"timezone {name} をこのマシンの時刻設定に反映できませんでした")


class ConfigError(UserError, ValueError):
    """設定ファイルの誤り。項目名と許容範囲を伝える文言で、そのまま表示してよい。"""


@dataclass(frozen=True)
class Setting:
    """設定の1項目。YAML の section.key と、Config の属性の対応と検証。"""

    attr: str
    section: str  # 空ならファイルの最上位に書く
    key: str
    kind: type
    valid: Callable[[Any], bool]
    rule: str

    @property
    def name(self) -> str:
        return f"{self.section}.{self.key}" if self.section else self.key


def _number(
    low: float, high: float = float("inf"), *, low_open: bool = False, high_open: bool = False
) -> Callable[[Any], bool]:
    def valid(value: Any) -> bool:
        above = low < value if low_open else low <= value
        below = value < high if high_open else value <= high
        return bool(above and below and value < float("inf"))

    return valid


def _always(_value: Any) -> bool:
    return True


def _exit_bounds(value: str) -> tuple[float, float, float, float] | None:
    try:
        left, top, right, bottom = map(float, value.split(","))
    except ValueError:
        return None
    if 0 <= left < right <= 1 and 0 <= top < bottom <= 1:
        return left, top, right, bottom
    return None


def parse_daytime(value: str) -> tuple[clock_time, clock_time]:
    """「HH:MM-HH:MM」の昼の時間帯を（始め, 終わり）にする。始めは終わりより前でなければならない。"""
    match = re.fullmatch(r"(\d{2}:\d{2})-(\d{2}:\d{2})", value)
    if match is None:
        raise ValueError(f"昼の時間帯は HH:MM-HH:MM の形で書いてください: {value!r}")
    try:
        start, end = (clock_time.fromisoformat(part) for part in match.groups())
    except ValueError:
        raise ValueError(f"昼の時間帯に存在しない時刻があります: {value!r}") from None
    if not start < end:
        raise ValueError("昼の時間帯の始めは終わりより前にしてください（日をまたげません）")
    return start, end


def _night_hours(value: Any) -> bool:
    from .features.night import parse_hours

    try:
        parse_hours(value)
    except (ValueError, TypeError):
        return False
    return True


def _daytime(value: Any) -> bool:
    try:
        parse_daytime(value)
    except ValueError:
        return False
    return True


SETTINGS: tuple[Setting, ...] = (
    Setting("data_dir", "", "data_dir", str, bool, "データの保存先のディレクトリ"),
    Setting(
        "timezone",
        "",
        "timezone",
        str,
        _always,
        "Asia/Tokyo などの IANA タイムゾーン名（空ならマシンの設定）",
    ),
    Setting(
        "pet_name",
        "",
        "pet_name",
        str,
        _always,
        f"{PET_NAME_MAX_LENGTH}文字以内の犬の名前（空なら名前を出さない）",
    ),
    Setting(
        "fps",
        "camera",
        "fps",
        float,
        _number(0, low_open=True),
        "0 より大きい数（1秒あたりの判定回数）",
    ),
    Setting(
        "timeout_ms",
        "camera",
        "timeout_ms",
        int,
        _number(0, low_open=True),
        "0 より大きい整数（ミリ秒）",
    ),
    Setting("retry_seconds", "camera", "retry_seconds", float, _number(0), "0 以上の数（秒）"),
    Setting(
        "verify_seconds",
        "detection",
        "verify_seconds",
        float,
        _number(0, low_open=True),
        "0 より大きい数（秒）",
    ),
    Setting(
        "clear_seconds",
        "detection",
        "clear_seconds",
        float,
        _number(0, low_open=True),
        "0 より大きい数（秒）",
    ),
    Setting("threshold", "detection", "threshold", int, _number(1, 255), "1〜255 の整数"),
    Setting(
        "color_threshold",
        "detection",
        "color_threshold",
        int,
        _number(0, 255),
        "0〜255 の整数（0 で色差の検知を無効化）",
    ),
    Setting(
        "min_area",
        "detection",
        "min_area",
        int,
        _number(0, low_open=True),
        "0 より大きい整数（画素）",
    ),
    Setting(
        "occupied_ratio",
        "detection",
        "occupied_ratio",
        float,
        _number(0, 1, low_open=True),
        "0 より大きく 1 以下の数",
    ),
    Setting("notifications", "notifications", "enabled", bool, _always, "true または false"),
    Setting(
        "watchdog_enabled",
        "watchdog",
        "enabled",
        bool,
        _always,
        "true または false（監視の停止とカメラの不調を管理者に知らせる）",
    ),
    Setting(
        "watchdog_minutes",
        "watchdog",
        "minutes",
        float,
        _number(1, 1440),
        "1〜1440 の数（分。停止や不調がこの時間続いたら知らせる）",
    ),
    Setting("clip_enabled", "clips", "enabled", bool, _always, "true または false"),
    Setting(
        "clip_before_seconds",
        "clips",
        "before_seconds",
        float,
        _number(0, 300),
        "0〜300 の数（秒）",
    ),
    Setting(
        "clip_after_seconds", "clips", "after_seconds", float, _number(0, 300), "0〜300 の数（秒）"
    ),
    Setting("clip_fps", "clips", "fps", float, _number(1, 30), "1〜30 の数"),
    Setting(
        "clip_max_width", "clips", "max_width", int, _number(160, 3840), "160〜3840 の整数（画素）"
    ),
    Setting("clip_memory_mb", "clips", "memory_mb", float, _number(8, 4096), "8〜4096 の数（MiB）"),
    Setting("clip_disk_mb", "clips", "disk_mb", float, _number(8), "8 以上の数（MiB）"),
    Setting("clip_auto_cleanup", "clips", "auto_cleanup", bool, _always, "true または false"),
    Setting("reentry_enabled", "reentry", "enabled", bool, _always, "true または false"),
    Setting("reentry_seconds", "reentry", "seconds", float, _number(0.2, 60), "0.2〜60秒"),
    Setting("reentry_margin", "reentry", "margin", float, _number(0, 0.2), "0〜0.2"),
    Setting(
        "reentry_high_distance",
        "reentry",
        "high_distance",
        float,
        _number(0.001, 0.3),
        "0.001〜0.3",
    ),
    Setting(
        "reentry_uncollected_minutes",
        "reentry",
        "uncollected_minutes",
        float,
        _number(0),
        "0以上の分数",
    ),
    Setting(
        "reentry_notice",
        "reentry",
        "notice",
        str,
        lambda v: v in ("medium", "high", "off"),
        "medium、high、off のいずれか",
    ),
    Setting(
        "reentry_quiet_hours",
        "reentry",
        "quiet_hours",
        str,
        lambda v: not v or all(h in {str(i) for i in range(24)} for h in v.split(",")),
        "0〜23の時をカンマ区切りにした文字列",
    ),
    Setting(
        "sheet_enabled",
        "sheet",
        "enabled",
        bool,
        _always,
        "true または false（シートの交換どきを知らせる）",
    ),
    Setting(
        "sheet_max_events",
        "sheet",
        "max_events",
        int,
        _number(0, 100),
        "0〜100 の整数（前回の交換からのトレー内のうんち・おしっこの回数。誤検知と判定した候補は除く。0 なら回数では知らせない）",
    ),
    Setting(
        "sheet_max_ratio",
        "sheet",
        "max_ratio",
        float,
        _number(0, 1),
        "0〜1 の数（汚れが監視範囲に占める割合。0 なら割合では知らせない）",
    ),
    Setting(
        "sheet_mischief",
        "sheet",
        "mischief",
        bool,
        _always,
        "true または false（シートを荒らされたら知らせる。犬の検出が必要。実験的）",
    ),
    Setting(
        "sheet_mischief_seconds",
        "sheet",
        "mischief_seconds",
        int,
        _number(10, 600),
        "10〜600 の整数（犬がいないのに大きな変化が続いたら知らせるまでの秒数）",
    ),
    Setting(
        "presence_min_minutes",
        "presence",
        "min_minutes",
        float,
        _number(1, 120),
        "1〜120 の数（分。これより短い不在は記録しない）",
    ),
    Setting(
        "presence_away_minutes",
        "presence",
        "away_minutes",
        float,
        _number(1, 240),
        "1〜240 の数（分。お留守番中に不在がこの時間続いたら知らせる）",
    ),
    Setting(
        "presence_exit_area",
        "presence",
        "exit_area",
        str,
        lambda value: not value.strip() or _exit_bounds(value) is not None,
        "空欄、または映像に対する0〜1の割合を「左,上,右,下」の順に並べた文字列",
    ),
    Setting(
        "digest_enabled",
        "digest",
        "enabled",
        bool,
        _always,
        "true または false（お留守番の間だけ静止画を残し、留守中のまとめを作る）",
    ),
    Setting(
        "digest_summary",
        "digest",
        "summary",
        bool,
        _always,
        "true または false（留守中のまとめに、判定器による短い文章の要約を付ける。年表を提供元に送る）",
    ),
    Setting(
        "digest_summary_images",
        "digest",
        "summary_images",
        bool,
        _always,
        "true または false（要約に静止画を4枚まで添える。静止画を提供元に送る）",
    ),
    Setting(
        "digest_snapshot_seconds",
        "digest",
        "snapshot_seconds",
        float,
        _number(10, 600),
        "10〜600 の数（秒。お留守番中に静止画を残す間隔）",
    ),
    Setting(
        "audio_threshold_db",
        "audio",
        "threshold_db",
        float,
        _number(6, 40),
        "6〜40 の数（dB。周りの静かなときの音量よりこれだけ大きい音を鳴き声の候補にする）",
    ),
    Setting(
        "audio_notify_seconds",
        "audio",
        "notify_seconds",
        float,
        _number(10, 600),
        "10〜600 の数（秒。お留守番中に10分のうちこれだけ鳴いていたら知らせる）",
    ),
    Setting(
        "away_reminder_hours",
        "away",
        "reminder_hours",
        float,
        _number(0, 72),
        "0〜72 の数（時間。お留守番を始めてからこの時間たったら、在宅に戻し忘れを知らせる。0 なら知らせない）",
    ),
    Setting(
        "night_enabled",
        "night",
        "enabled",
        bool,
        _always,
        "true または false（夜の間だけ静止画を残し、夜ごとの夜間のまとめを作る）",
    ),
    Setting(
        "night_hours",
        "night",
        "hours",
        str,
        _night_hours,
        "HH:MM-HH:MM の形の夜の時間帯（日をまたいでよい。例: 22:00-07:00）",
    ),
    Setting(
        "night_notify",
        "night",
        "notify",
        bool,
        _always,
        "true または false（朝に昨夜のまとめを知らせる）",
    ),
    Setting(
        "audio_model",
        "audio",
        "model",
        bool,
        _always,
        "true または false（鳴き声らしさを YAMNet で確かめる。setup-vocal-model と uv sync --extra audio-model が要る）",
    ),
    Setting(
        "audio_keep_days",
        "audio",
        "keep_days",
        int,
        _number(0, 30),
        "0〜30 の整数（日。鳴き声の区間の音を評価用に残す日数。0 なら残さない）",
    ),
    Setting(
        "trends_notify",
        "trends",
        "notify",
        bool,
        _always,
        "true または false（移動・睡眠・トイレの記録が2日続けていつもと違うときに知らせる）",
    ),
    Setting(
        "floor_judge",
        "floor",
        "judge",
        bool,
        _always,
        "true または false（床の候補の画像を判定器に渡し、嘔吐・下痢らしい跡か確かめる。"
        "画像を提供元に送る）",
    ),
    Setting(
        "floor_notify",
        "floor",
        "notify",
        bool,
        _always,
        "true または false（床の候補を通知する。false なら記録だけ）",
    ),
    Setting("dog_enabled", "dog", "enabled", bool, _always, "true または false"),
    Setting("dog_fps", "dog", "fps", float, _number(0.2, 10), "0.2〜10 の数"),
    Setting(
        "dog_confidence",
        "dog",
        "confidence",
        float,
        _number(0, 1, low_open=True, high_open=True),
        "0 より大きく 1 未満の数",
    ),
    Setting(
        "dog_exit_seconds",
        "dog",
        "exit_seconds",
        float,
        _number(0, 60, low_open=True),
        "60 以下で、2 / dog.fps 以上の数（秒）",
    ),
    Setting(
        "dog_clip_cooldown_seconds",
        "dog",
        "clip_cooldown_seconds",
        float,
        _number(0),
        "0 以上の数（秒）",
    ),
    Setting(
        "early_alert_stay_seconds",
        "early_alert",
        "stay_seconds",
        float,
        _number(1, 600),
        "1〜600 の数（秒。同じ場所にこの時間とどまったら見守り通知を送る）",
    ),
    Setting(
        "early_alert_cooldown_seconds",
        "early_alert",
        "cooldown_seconds",
        float,
        _number(0, 3600),
        "0〜3600 の数（秒。次の見守り通知までの最短の間隔）",
    ),
    Setting(
        "review_provider",
        "review",
        "provider",
        str,
        lambda value: value in REVIEW_PROVIDERS,
        f"{_REVIEW_PROVIDER_NAMES} のいずれか",
    ),
    Setting(
        "review_model",
        "review",
        "model",
        str,
        valid_review_model,
        "英数字で始まるモデル名（空なら選んだ判定器の既定）",
    ),
    Setting(
        "review_fallback",
        "review",
        "fallback",
        str,
        lambda value: all(
            _valid_fallback_entry(entry) for entry in value.split(",") if entry.strip()
        ),
        f"{_REVIEW_PROVIDER_NAMES} をカンマで区切った並び。「判定器:モデル」でモデルも選べる"
        "（空なら切り替えない）",
    ),
    Setting(
        "review_max_per_hour",
        "review",
        "max_per_hour",
        int,
        _number(0, 1000),
        "0〜1000 の整数（監視中に判定器を呼ぶ1時間あたりの上限。0 で上限なし）",
    ),
    Setting(
        "review_defer_short_visits",
        "review",
        "defer_short_visits",
        bool,
        _always,
        "true または false（試行。短い犬の出入りの判定順を下げる）",
    ),
    Setting(
        "video_review_enabled",
        "features",
        "video_review",
        bool,
        _always,
        "true または false（run --video-review と同じ）",
    ),
    Setting(
        "early_alert_enabled",
        "features",
        "early_alert",
        bool,
        _always,
        "true または false（run --early-alert と同じ）",
    ),
    Setting(
        "track_tray_enabled",
        "features",
        "track_tray",
        bool,
        _always,
        "true または false（--track-tray と同じ）",
    ),
    Setting(
        "activity_map_enabled",
        "features",
        "activity_map",
        bool,
        _always,
        "true または false（run --activity-map と同じ）",
    ),
    Setting(
        "detect_outside_enabled",
        "features",
        "detect_outside",
        bool,
        _always,
        "true または false（--detect-outside と同じ）",
    ),
    Setting(
        "audio_enabled",
        "features",
        "audio",
        bool,
        _always,
        "true または false（run --audio と同じ。カメラの音声から鳴いていた時間を記録する。実験的）",
    ),
    Setting(
        "presence_enabled",
        "features",
        "presence",
        bool,
        _always,
        "true または false（run --presence と同じ。床面の登録と犬の検出が必要）",
    ),
    Setting(
        "floor_objects_enabled",
        "features",
        "floor_objects",
        bool,
        _always,
        "true または false（run --floor-objects と同じ。床面の登録と犬の検出が必要）",
    ),
)
SETTINGS += (
    Setting(
        "sleep_enabled", "sleep", "enabled", bool, _always, "true または false（--sleep と同じ）"
    ),
    Setting(
        "sleep_still_minutes",
        "sleep",
        "still_minutes",
        float,
        _number(1, 60),
        "1〜60 の数（分。この時間静止が続いたら寝ているとみなす）",
    ),
    Setting(
        "sleep_stir_seconds",
        "sleep",
        "stir_seconds",
        float,
        _number(0, 120),
        "0〜120 の数（秒。寝ている途中の身じろぎとして許す動きの長さ）",
    ),
    Setting(
        "sleep_daytime",
        "sleep",
        "daytime",
        str,
        _daytime,
        "HH:MM-HH:MM の形で、始めが終わりより前の時間帯（日をまたげない。睡眠の集計の昼）",
    ),
    Setting(
        "gui_host",
        "gui",
        "host",
        str,
        valid_listen_host,
        "待ち受ける IP アドレス（既定は同じマシンだけの 127.0.0.1）",
    ),
    Setting("gui_port", "gui", "port", int, _number(1, 65535), "1〜65535 の整数"),
    Setting(
        "gui_public_url",
        "gui",
        "public_url",
        str,
        valid_public_url,
        "外から開くときの https://ドメイン名（空なら外から開かない。開発用に http://localhost も可）",
    ),
    Setting(
        "gui_trusted_proxies",
        "gui",
        "trusted_proxies",
        str,
        valid_proxies,
        "転送のヘッダーを信頼するプロキシの IP アドレスかネットワーク（カンマ区切り。* は不可）",
    ),
    Setting(
        "gui_session_idle_hours",
        "gui",
        "session_idle_hours",
        float,
        _number(1, 720),
        "1〜720 の数（操作がないままこの時間が過ぎるとログアウト）",
    ),
    Setting(
        "gui_session_max_days",
        "gui",
        "session_max_days",
        float,
        _number(1, 365),
        "1〜365 の数（ログインからこの日数が過ぎるとログアウト）",
    ),
    Setting(
        "gui_live_h264",
        "gui",
        "live_h264",
        bool,
        _always,
        "true または false（ホームのライブ映像をカメラの H.264 のまま届ける。カメラへ RTSP をもう1本つなぐ）",
    ),
    Setting(
        "gui_theme",
        "gui",
        "theme",
        str,
        lambda value: value in THEME_NAMES,
        "professional か dog（以前のデザインテーマ。いまは使いません）",
    ),
)
SETTINGS_BY_ATTR = {setting.attr: setting for setting in SETTINGS}
SETTINGS_BY_NAME = {(setting.section, setting.key): setting for setting in SETTINGS}
SECTIONS = tuple(dict.fromkeys(setting.section for setting in SETTINGS if setting.section))
# 以前の名前。読み込めるようにし、新しい名前を警告で案内する。
RENAMED = {("features", "codex"): ("features", "video_review")}


def _check(setting: Setting, value: Any) -> None:
    """型と範囲を確かめ、違えば項目名と許容範囲を伝える。"""
    if setting.kind is bool:
        ok = isinstance(value, bool)
    elif setting.kind is str:
        ok = isinstance(value, str)
    elif setting.kind is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    else:
        ok = isinstance(value, int | float) and not isinstance(value, bool)
    if not ok or not setting.valid(value):
        raise ConfigError(f"{setting.name} は{setting.rule}で指定してください（値: {value!r}）")


@dataclass(frozen=True)
class Config:
    """config.yaml の動作設定。作成時に検証し、作った後は変えない（変えるときは replace）。"""

    fps: float = 3.0
    timeout_ms: int = 5000
    retry_seconds: float = 2.0
    verify_seconds: float = 3.0
    clear_seconds: float = 3.0
    threshold: int = 30
    color_threshold: int = 20
    min_area: int = 40
    occupied_ratio: float = 0.18
    notifications: bool = True
    watchdog_enabled: bool = True
    watchdog_minutes: float = 5
    data_dir: str = "data"
    clip_enabled: bool = True
    clip_before_seconds: float = 30
    clip_after_seconds: float = 30
    clip_fps: float = 5
    clip_max_width: int = 1280
    clip_memory_mb: float = 256
    clip_disk_mb: float = DEFAULT_DISK_MIB
    clip_auto_cleanup: bool = True
    reentry_enabled: bool = False
    reentry_seconds: float = 2
    reentry_margin: float = 0.02
    reentry_high_distance: float = 0.04
    reentry_uncollected_minutes: float = 30
    reentry_notice: str = "medium"
    reentry_quiet_hours: str = ""
    sheet_enabled: bool = True
    sheet_max_events: int = 6
    sheet_max_ratio: float = 0.3
    sheet_mischief: bool = False
    sheet_mischief_seconds: int = 60
    floor_notify: bool = True
    floor_judge: bool = False
    trends_notify: bool = True
    night_enabled: bool = False
    night_hours: str = "22:00-07:00"
    night_notify: bool = False
    away_reminder_hours: float = 12
    audio_threshold_db: float = 15
    audio_notify_seconds: float = 60
    audio_model: bool = False
    audio_keep_days: int = 0
    digest_enabled: bool = True
    digest_snapshot_seconds: float = 60
    digest_summary: bool = False
    digest_summary_images: bool = False
    presence_min_minutes: float = 3
    presence_away_minutes: float = 10
    presence_exit_area: str = ""
    dog_enabled: bool = False
    dog_fps: float = 1
    dog_confidence: float = 0.4
    dog_exit_seconds: float = 2
    dog_clip_cooldown_seconds: float = 60
    pet_name: str = ""
    timezone: str = ""
    early_alert_stay_seconds: float = 4
    early_alert_cooldown_seconds: float = 30
    review_provider: str = "codex"
    review_model: str = ""
    review_fallback: str = ""
    review_max_per_hour: int = 20
    review_defer_short_visits: bool = False
    video_review_enabled: bool = False
    early_alert_enabled: bool = False
    track_tray_enabled: bool = False
    activity_map_enabled: bool = False
    detect_outside_enabled: bool = False
    sleep_enabled: bool = False
    floor_objects_enabled: bool = False
    presence_enabled: bool = False
    audio_enabled: bool = False
    sleep_still_minutes: float = 5
    sleep_stir_seconds: float = 10
    sleep_daytime: str = "09:00-18:00"
    gui_host: str = LOCAL_HOST
    gui_port: int = DEFAULT_PORT
    gui_public_url: str = ""
    gui_trusted_proxies: str = DEFAULT_TRUSTED_PROXIES
    gui_session_idle_hours: float = 168
    gui_session_max_days: float = 30
    gui_live_h264: bool = True
    gui_theme: str = "professional"

    def __post_init__(self) -> None:
        for setting in SETTINGS:
            _check(setting, getattr(self, setting.attr))
        try:
            # 前後の空白を除いた名前を持つ。不変なので object.__setattr__ で一度だけ設定する。
            object.__setattr__(self, "pet_name", validated_pet_name(self.pet_name))
            validate_timezone(self.timezone)
        except ValueError as error:
            raise ConfigError(str(error)) from None
        # 犬の検出の間隔より短い時間では、退場を判断できない。
        if self.dog_exit_seconds < 2 / self.dog_fps:
            raise ConfigError(
                f"dog.exit_seconds は 2 / dog.fps（{2 / self.dog_fps:g}秒）以上にしてください"
            )

    @classmethod
    def load(cls, path: str | Path) -> Self:
        """設定ファイルを読む。ファイルがなければ既定値。"""
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:
            raise ConfigError(f"{path} を YAML として読めません") from None
        return cls(**settings_from_yaml(data))

    def to_sections(self) -> dict[str, Any]:
        """設定ファイルと同じセクションの形の辞書（show-config で表示する）。"""
        result: dict[str, Any] = {}
        for setting in SETTINGS:
            value = getattr(self, setting.attr)
            if setting.section:
                result.setdefault(setting.section, {})[setting.key] = value
            else:
                result[setting.key] = value
        return result

    @property
    def presence_exit_bounds(self) -> tuple[float, float, float, float] | None:
        return _exit_bounds(self.presence_exit_area)

    @property
    def fallback_judges(self) -> tuple[tuple[str, str], ...]:
        """review.fallback に並べた予備の判定器と、そのモデル（空ならその判定器の既定）。

        主の判定器と同じもの（モデルを書かないか、主と同じモデル）と、重複は除く。
        """
        found: list[tuple[str, str]] = []
        for entry in self.review_fallback.split(","):
            if not entry.strip():
                continue
            provider, model = _fallback_entry(entry)
            if provider == self.review_provider and model in ("", self.review_model):
                continue
            if (provider, model) not in found:
                found.append((provider, model))
        return tuple(found)

    @property
    def fallback_providers(self) -> tuple[str, ...]:
        """review.fallback に並べた予備の判定器の名前（重複は除く）。"""
        return tuple(dict.fromkeys(provider for provider, _ in self.fallback_judges))

    def enabled_features(self) -> list[str]:
        """有効な機能の名前（起動時のログに出す）。"""
        names = {
            "clip_enabled": "動画保存",
            "dog_enabled": "犬の検出",
            "reentry_enabled": "トイレをした後にまたトレーに入ったことを検知",
            "video_review_enabled": "動画の自動判定",
            "early_alert_enabled": "見守り通知",
            "track_tray_enabled": "トレー追従",
            "activity_map_enabled": "行動マップ",
            "detect_outside_enabled": "トレー外検知",
            "sleep_enabled": "睡眠の記録",
            "floor_objects_enabled": "床の候補",
            "presence_enabled": "不在の記録",
            "audio_enabled": "鳴き声の記録",
            "notifications": "通知",
        }
        return [text for attr, text in names.items() if getattr(self, attr)]


def settings_from_yaml(data: Any) -> dict[str, Any]:
    """YAML の内容を Config の属性名の辞書にする。

    セクションの書き方（clips: {enabled: true}）と、0.1.0 の開発中の平らな書き方
    （clip_enabled: true）の両方を読む。平らな書き方には、新しい書き方を警告で案内する。
    """
    if not isinstance(data, dict):
        raise ConfigError("設定ファイルは「項目: 値」の形で書いてください")
    values: dict[str, Any] = {}
    legacy: list[str] = []
    for key, value in data.items():
        if key in SECTIONS and isinstance(value, dict):
            for inner, inner_value in value.items():
                renamed = RENAMED.get((key, inner))
                if renamed is not None:
                    legacy.append(f"{key}.{inner} → {renamed[0]}.{renamed[1]}")
                setting = SETTINGS_BY_NAME.get(renamed or (key, inner))
                if setting is None:
                    raise ConfigError(f"{key}.{inner} という設定項目はありません")
                _store(values, setting, inner_value)
        elif (setting := SETTINGS_BY_NAME.get(("", key))) is not None:
            _store(values, setting, value)
        elif (setting := SETTINGS_BY_ATTR.get(key)) is not None:
            legacy.append(f"{key} → {setting.name}")
            _store(values, setting, value)
        else:
            raise ConfigError(f"{key} という設定項目はありません")
    if legacy:
        logger.warning(
            "古い書き方の設定項目があります。次のように書き換えてください: %s", "、".join(legacy)
        )
    return values


def _store(values: dict[str, Any], setting: Setting, value: Any) -> None:
    if setting.attr in values:
        raise ConfigError(f"{setting.name} が二重に設定されています")
    values[setting.attr] = value


def with_flags(
    config: Config,
    *,
    video_review: bool = False,
    early_alert: bool = False,
    track_tray: bool = False,
    activity_map: bool = False,
    detect_outside: bool = False,
    dog: bool = False,
    sleep: bool = False,
    floor_objects: bool = False,
    presence: bool = False,
    audio: bool = False,
) -> Config:
    """コマンドラインのフラグで有効にした機能を、設定に重ねる（フラグは有効にするだけ）。"""
    return replace(
        config,
        video_review_enabled=config.video_review_enabled or video_review,
        early_alert_enabled=config.early_alert_enabled or early_alert,
        track_tray_enabled=config.track_tray_enabled or track_tray,
        activity_map_enabled=config.activity_map_enabled or activity_map,
        detect_outside_enabled=config.detect_outside_enabled or detect_outside,
        dog_enabled=config.dog_enabled or dog,
        sleep_enabled=config.sleep_enabled or sleep,
        floor_objects_enabled=config.floor_objects_enabled or floor_objects,
        presence_enabled=config.presence_enabled or presence,
        audio_enabled=config.audio_enabled or audio,
    )


def check_monitor_features(config: Config) -> Config:
    """監視で使う機能の組み合わせを確かめ、必要な機能を補った設定を返す。

    足りない条件は、設定ファイルの項目名とフラグの両方を示して伝える。
    """
    if config.detect_outside_enabled and not config.video_review_enabled:
        raise ConfigError(
            "トレー外検知（features.detect_outside / --detect-outside）には、"
            "動画の自動判定（features.video_review / --video-review）が必要です"
        )
    if config.video_review_enabled and not config.clip_enabled:
        raise ConfigError(
            "動画の自動判定（features.video_review / --video-review）には、"
            "動画保存（clips.enabled）を有効にしてください"
        )
    if config.reentry_enabled:
        if config.track_tray_enabled or not config.clip_enabled:
            raise ConfigError("再侵入検知には、固定トレーと clips.enabled: true が必要です")
        config = replace(config, dog_enabled=True)
    needs_dog = (
        config.activity_map_enabled
        or config.detect_outside_enabled
        or config.sleep_enabled
        or config.floor_objects_enabled
        or config.presence_enabled
        or config.sheet_mischief
    )
    if needs_dog and not config.dog_enabled:
        logger.info(
            "行動マップ・トレー外検知・睡眠の記録・床の候補・不在の記録・シートのイタズラ検知のため、"
            "犬の検出を有効にします"
        )
        return replace(config, dog_enabled=True)
    return config
