"""映像に残った便の通知の権利を取る処理（AssessmentStore.claim_stool_notice）のテスト。"""

import random
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from poop_detector.records.database import Database
from poop_detector.video.clip_reviews import AssessmentStore

START = datetime(2026, 1, 1, tzinfo=UTC)
STEP = 1000


def stamp(minute: float | None) -> str | None:
    return None if minute is None else (START + timedelta(minutes=minute)).isoformat()


class CountingDatabase(Database):
    """SQLite が実行した命令の数を数える。時間で測らず、マシンの速さに左右されないようにする。"""

    steps = 0

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        def count() -> int:
            self.steps += STEP
            return 0

        with super().connect() as db:
            db.set_progress_handler(count, STEP)
            yield db


def add(db, clip_id, *, scene="tray", seen=None, clear=None, observed=None, **values):
    db.execute(
        "INSERT INTO clips (id,source,requested_at,status,scene_signature,label) "
        "VALUES (?,'dog_visit',?,'ready',?,?)",
        (clip_id, stamp(0), scene, values.get("human_label")),
    )
    db.execute(
        "INSERT INTO video_assessments (clip_id,label,assessed_at,provider,location,observed_at,"
        "stool_seen_at,stool_clear_at,notice_claimed,stool_notice_claimed) "
        "VALUES (?,?,?,'codex',?,?,?,?,?,?)",
        (
            clip_id,
            values.get("label"),
            stamp(0),
            values.get("location"),
            stamp(observed),
            stamp(seen),
            stamp(clear),
            values.get("notice_claimed", 0),
            values.get("stool_claimed", 0),
        ),
    )


def claimed(database, clip_id):
    with database.connect() as db:
        return db.execute(
            "SELECT stool_notice_claimed FROM video_assessments WHERE clip_id=?", (clip_id,)
        ).fetchone()[0]


@pytest.mark.parametrize(
    ("sent", "clear", "expected"),
    [
        (10, None, False),  # 片付けの根拠がなければ、同じ便とみなす
        (10, 15, True),  # 前の通知との間に片付けた
        (10, 5, False),  # 片付けは前の通知より前
        (10, 10, False),  # 境目の時刻は、間に含めない
        (10, 20, False),
        (30, 25, True),  # 後の動画が先に通知されていても、間に片付けていれば別の便
        (30, 35, False),
        (30, 30, False),
    ],
)
def test_claim_depends_on_a_clear_tray_between_notices(tmp_path, sent, clear, expected):
    database = Database(tmp_path / "events.sqlite3")
    with database.connect() as db:
        add(db, "sent", seen=sent, stool_claimed=1)
        add(db, "candidate", seen=20)
        # 別の画角の片付けは、根拠にしない。
        add(db, "elsewhere", scene="other", clear=(sent + 20) / 2)
        if clear is not None:
            add(db, "clean", clear=clear)
    assert AssessmentStore(database).claim_stool_notice("candidate") is expected
    assert claimed(database, "candidate") == (1 if expected else -1)


def test_claims_match_the_definition_for_random_histories(tmp_path):
    """保存済みの判定のどんな並びでも、定義どおりに総当たりで求めた結果と一致する。"""
    # 再現できる人工データを作るだけで、秘密の値には使わない。
    rng = random.Random(414)  # noqa: S311
    for case in range(150):
        rows = [
            {
                "scene": rng.choice(("tray", "other", None)),
                "seen": rng.choice((None, rng.randrange(40))),
                "clear": rng.choice((None, None, rng.randrange(40))),
                "observed": rng.choice((None, rng.randrange(40))),
                "label": rng.choice((None, "feces", "both", "urine")),
                "location": rng.choice((None, "tray", "outside")),
                "notice_claimed": rng.randrange(2),
                "stool_claimed": rng.choice((-1, 0, 1)),
                "human_label": rng.choice((None, None, None, "feces")),
            }
            for _ in range(rng.randrange(1, 9))
        ]
        database = Database(tmp_path / f"{case}.sqlite3")
        with database.connect() as db:
            for index, row in enumerate(rows):
                add(db, str(index), **row)
        target = rows[0]
        blocked = False
        for row in rows:
            by_notice = (
                row["notice_claimed"]
                and row["label"] in ("feces", "both")
                and row["location"] != "outside"
            )
            at = row["seen"] if row["seen"] is not None else row["observed"]
            if row["scene"] != target["scene"] or at is None or target["seen"] is None:
                continue
            if not (row["stool_claimed"] == 1 or by_notice):
                continue
            if row["seen"] is None and abs(at - target["seen"]) >= 10:
                continue
            low, high = sorted((at, target["seen"]))
            blocked |= not any(
                other["scene"] == target["scene"]
                and other["clear"] is not None
                and low < other["clear"] < high
                for other in rows
            )
        expected = (
            target["seen"] is not None
            and target["stool_claimed"] <= 0
            and target["human_label"] is None
            and not blocked
        )
        assert AssessmentStore(database).claim_stool_notice("0") is expected, (case, rows)


def test_claim_work_grows_linearly_with_the_history(tmp_path):
    """判定がたまっても、書き込みのロックを長く持たない。

    保留した候補の数だけ続けて呼ぶので、1回が遅いと、ほかの書き込みが
    database is locked で失敗し、監視まで止まった。
    """

    def steps(count):
        database = CountingDatabase(tmp_path / f"{count}.sqlite3")
        with database.connect() as db:
            for index in range(count):
                add(db, f"sent{index}", seen=index * 2, stool_claimed=1)
                add(db, f"clean{index}", clear=index * 2 + 1)
            add(db, "candidate", seen=count * 2)
        database.steps = 0
        assert AssessmentStore(database).claim_stool_notice("candidate")
        return database.steps

    assert steps(800) < steps(200) * 6
