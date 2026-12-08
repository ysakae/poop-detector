"""確認待ちの検知を画像で確かめるときに添える、検知の前後の動画と、動画がない理由。"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from ..video.clips import PENDING_STATUSES, ClipRow

if TYPE_CHECKING:
    from ..records.events import EventRow
    from ..video.clips import ClipStore

# 検知は犬が離れてから確定するので、検知より前に終わった動画にも排泄が映る。この秒数まで遡る。
BEFORE_SECONDS = 120
# 要求の時刻で動画を探す範囲。録画は要求の前から始まり、まとめた録画は要求から数分続く。
SEARCH_MARGIN = timedelta(minutes=10)
# 検知の時刻を含む動画は、この秒数だけ手前から再生する。
LEAD_SECONDS = 10


def _missing_reason(clips: "ClipStore", event_id: str) -> str:
    """検知の動画を再生できない理由。"""
    clip_id = clips.for_event(event_id)
    clip = clips.get(clip_id) if clip_id else None
    if clip is None:
        return "この検知の動画はありません。"
    if clip["status"] in PENDING_STATUSES:
        return "この検知の動画は保存中です。"
    if clip["status"] == "failed":
        reason = clip["error"] or "原因は記録されていません"
        return f"この検知の動画は保存できませんでした（{reason}）。"
    if clip["status"] in ("removing", "removed"):
        return "この検知の動画は整理済みです。"
    return "この検知の動画ファイルを確認できません。"


def event_video(clips: "ClipStore", row: "EventRow") -> dict[str, Any]:
    """検知の確認に使う動画。検知の動画、検知の時刻を含む動画、直前に終わった動画の順に選ぶ。

    id がなければ再生できる動画はない。reason は検知の動画がない理由（あれば空）。
    at は検知の時刻の動画内の秒数（動画に含まれるときだけ）。
    """
    from .pages import local_time

    detected = datetime.fromisoformat(row["timestamp"])
    best: tuple[tuple[bool, bool, datetime], dict[str, Any]] | None = None
    for clip in clips.ready_between(detected - SEARCH_MARGIN, detected + SEARCH_MARGIN):
        if not clip["start_at"] or not clip["duration"]:
            continue
        start = datetime.fromisoformat(clip["start_at"])
        end = start + timedelta(seconds=clip["duration"])
        own = clip["event_id"] == row["id"]
        if not own and (start > detected or end < detected - timedelta(seconds=BEFORE_SECONDS)):
            continue
        if clips.video_path(cast(ClipRow, clip)) is None:
            continue
        inside = start <= detected <= end
        rank = (own, inside, end)
        if best is None or rank > best[0]:
            at = (detected - start).total_seconds() if inside else None
            what = "検知の動画" if own else "検知の時刻を含む動画" if inside else "検知の直前の動画"
            best = (
                rank,
                {
                    "id": clip["id"],
                    "what": what,
                    "start": local_time(start.isoformat()),
                    "end": local_time(end.isoformat())[-8:],
                    "at": at,
                    "seek": f"#t={max(0.0, at - LEAD_SECONDS):g}" if at is not None else "",
                },
            )
    found = best[1] if best else {"id": ""}
    own_found = best is not None and best[0][0]
    return {**found, "reason": "" if own_found else _missing_reason(clips, row["id"])}
