"""一覧を決まった件数ずつのページに分ける（動画の一覧と確認待ちで共通）。"""

from collections.abc import Callable
from typing import Any


def clamp_page(requested: str | int, total: int, per_page: int) -> int:
    """?page= の値を、1 から最後のページまでのページ番号にする。数字でなければ 1。"""
    if isinstance(requested, str):
        requested = int(requested) if requested.isdecimal() else 1
    pages = max(1, -(-total // per_page))
    return min(max(1, requested), pages)


def pager(
    number: int, total: int, per_page: int, url: Callable[[int], str]
) -> dict[str, Any] | None:
    """ページ送り（何件目からか、前後のページの URL）。1ページに収まるときは出さない。

    url はページ番号から URL を作る。1ページ目は ?page= を付けない URL にする。
    """
    if total <= per_page:
        return None
    start = (number - 1) * per_page
    return {
        "first": start + 1,
        "last": min(start + per_page, total),
        "total": total,
        "prev": url(number - 1) if number > 1 else None,
        "next": url(number + 1) if start + per_page < total else None,
    }
