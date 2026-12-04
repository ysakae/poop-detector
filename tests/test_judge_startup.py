"""監視の起動時に主の判定器を確認できなくても、監視を止めずに判定を続ける処理を確認する。"""

from datetime import UTC, datetime

import pytest

# cli_env はフィクスチャとして引数で受け取るので、名前を読み込むだけで使う。
from test_cli import cli_env, register_scene, spot_scene, use_camera  # noqa: F401
from test_judge_fallback import Judge
from test_video_review import FECES, ready

from poop_detector.config import Config
from poop_detector.video.clips import ClipStore
from poop_detector.video.judge_failures import JudgeCallError
from poop_detector.video.judge_source import (
    FallbackJudges,
    FixedJudge,
    JudgeChoice,
    UnavailableJudge,
    startup_judge,
)
from poop_detector.video.review import Review


class Builder:
    """判定器の名前ごとに偽の判定器を返し、作った回数を数える。"""

    def __init__(self, judges):
        self.judges = judges
        self.built = []

    def __call__(self, provider, model):
        self.built.append((provider, model))
        return self.judges[provider]


def test_startup_judge_returns_the_checked_judge_when_it_is_ready():
    primary = Judge("主")
    judge = startup_judge("gemini", "model-a", build=Builder({"gemini": primary}))
    assert judge is primary


def test_startup_judge_keeps_going_when_the_primary_check_fails(caplog):
    primary = Judge("主", ready=False)
    with caplog.at_level("WARNING", logger="poop_detector.video.judge_source"):
        judge = startup_judge("gemini", "model-a", build=Builder({"gemini": primary}))
    assert isinstance(judge, UnavailableJudge)
    # 理由（このパッケージの案内）をログに残す。
    assert "主の判定器（gemini）を確認できません" in caplog.text
    assert "ログインしてください" in caplog.text


def test_unavailable_judge_fails_each_call_until_the_primary_becomes_ready():
    primary = Judge("主", ready=False)
    build = Builder({"gemini": primary})
    judge = UnavailableJudge("gemini", "model-a", build=build)
    # 判定器の停止として数えられるよう、呼び出しの失敗として送出する。
    with pytest.raises(JudgeCallError) as failure:
        judge.judge(None, "", [], {})
    assert (failure.value.kind, failure.value.detail) == ("other", "check")
    assert primary.calls == 0
    primary.ready = True
    assert judge.judge(None, "", [], {}) == {}
    assert judge.judge(None, "", [], {}) == {}
    assert primary.calls == 2
    # 使えると分かったあとは、作り直さない。
    assert build.built == [("gemini", "model-a"), ("gemini", "model-a")]


def test_unavailable_judge_keeps_the_kind_of_the_check_failure():
    class Gone(Judge):
        def check(self):
            raise JudgeCallError("モデルを選べません", "unsupported", "model")

    judge = UnavailableJudge("gemini", "gone", build=Builder({"gemini": Gone("主")}))
    with pytest.raises(JudgeCallError) as failure:
        judge.judge(None, "", [], {})
    assert (failure.value.kind, failure.value.detail) == ("unsupported", "model")


def fallback_from(primary, spares, *, now):
    return FallbackJudges(
        FixedJudge(JudgeChoice(primary, "gemini", "model-a")),
        tuple((provider, "") for provider in spares),
        build=lambda provider, model: spares[provider],
        clock=lambda: now[0],
    )


def test_skip_primary_starts_from_the_first_ready_spare(caplog):
    now = [0.0]
    offline, spare = Judge("未ログイン", ready=False), Judge("予備")
    judges = fallback_from(Judge("主"), {"codex": offline, "claude": spare}, now=now)
    with caplog.at_level("WARNING", logger="poop_detector.video.judge_source"):
        assert judges.skip_primary() is True
    choice = judges.current()
    assert (choice.judge, choice.provider, choice.model) == (spare, "claude", None)
    assert "予備の判定器（claude）から判定を始めます" in caplog.text
    # しばらくしたら主の判定器に戻して試す。
    now[0] = FallbackJudges.RETURN_SECONDS
    assert choice.judge is not judges.current().judge


def test_skip_primary_keeps_the_primary_when_no_spare_is_ready(caplog):
    now = [0.0]
    primary = Judge("主")
    judges = fallback_from(primary, {"codex": Judge("未ログイン", ready=False)}, now=now)
    with caplog.at_level("WARNING", logger="poop_detector.video.judge_source"):
        assert judges.skip_primary() is False
    assert judges.current().judge is primary
    assert "予備の判定器も使えません" in caplog.text


def test_monitor_judges_start_from_a_spare_when_the_primary_cannot_be_checked(tmp_path, caplog):
    from poop_detector.commands.run import judge_source

    spare = Judge("予備")
    primary = UnavailableJudge(
        "gemini", "gone", build=Builder({"gemini": Judge("主", ready=False)})
    )
    config = Config(review_provider="gemini", review_model="gone", review_fallback="claude")
    with caplog.at_level("WARNING", logger="poop_detector.video.judge_source"):
        judges = judge_source(
            str(tmp_path / "missing.yaml"), config, primary, build=lambda *_: spare
        )
    choice = judges.current()
    assert (choice.judge, choice.provider) == (spare, "claude")


def test_review_counts_failures_while_no_judge_is_usable_and_recovers(tmp_path):
    """主も予備も使えない間は判定器の停止として数え、動画は未判定のまま試し直す。"""
    store = ClipStore(tmp_path)
    when = datetime.now(UTC)
    clip_id = ready(store, when)
    primary = Judge("主", ready=False)
    judge = UnavailableJudge("gemini", "gone", build=Builder({"gemini": primary}))

    def inspect(path, row, chosen):
        chosen.judge(path.parent, "", [], {})
        return FECES

    review = Review(store, inspect, judges=FixedJudge(JudgeChoice(judge, "gemini", "gone")))
    for failures in (1, 2, 3):
        assert review.run(limit=1, since=when.isoformat()) == (0, 1)
        assert review.judge_failures == failures
    # 試し直しに残るので、判定器が戻れば同じ動画を判定する。
    assert clip_id in review.retries
    primary.ready = True
    assert review.run(limit=1, since=when.isoformat()) == (1, 0)
    assert review.judge_failures == 0
    assert store.assessments.get(clip_id)["label"] == "feces"


def test_run_starts_the_monitor_even_when_the_primary_check_fails(cli_env, monkeypatch):  # noqa: F811
    """起動時の確認に失敗しても、run は終了コード 2 で止まらず監視へ進む。"""
    from poop_detector.commands import run as run_module

    monkeypatch.setattr(
        "poop_detector.video.providers.build_judge",
        lambda provider, model="", effort="": Judge(provider, ready=False),
    )
    use_camera(cli_env, spot_scene()[0])
    register_scene(cli_env)
    started = []
    monkeypatch.setattr(run_module, "watch", lambda *args: started.append(args[-1]) or 0)
    (cli_env.path / "config.yaml").write_text(
        f"data_dir: {cli_env.root}\nfeatures: {{video_review: true}}\n"
        "review: {provider: gemini, model: gone}\n"
    )
    assert cli_env.run("run") == 0
    assert len(started) == 1
    assert isinstance(started[0], UnavailableJudge)
