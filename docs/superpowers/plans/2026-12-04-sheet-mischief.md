# トイレシートのイタズラ検知 実装計画

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 犬がトイレシートを引きずり出したまま離れたら、一度だけ家族に知らせる実験的な監視の拡張を足す。

**Architecture:** `experimental/sheet_mischief.py` の `SheetMischiefExtension`（`MonitorExtension`）が、`DogExtension.state` と差分の観測から「犬はトレーにいないのに大きな変化が続いている」状態と「トレーを見失い続けている」状態を判断し、`ToiletNotifier.send_sheet_mischief()` で知らせる。`standard_extensions` が `DogExtension` の後ろに組み込む。`Monitor` は変えない。

**Tech Stack:** Python 3.12、NumPy、pytest、uv。

**Spec:** `docs/superpowers/specs/2026-12-04-sheet-mischief-design.md`

## Global Constraints

- 設定は `sheet.mischief`（bool、既定 `false`）と `sheet.mischief_seconds`（int、10〜600、既定 `60`）。CLI のフラグは足さない。
- `sheet.mischief` が有効なら犬検出を有効にする（`check_monitor_features` の `needs_dog`）。
- 大きな変化 ＝ `kind == "unstable"`、または `kind == "occupied"` かつ `score >= config.occupied_ratio`。端に接する小さな `occupied` は数えない。
- 定数：`START_WINDOW = 30.0`（犬が離れてから変化が始まるまでの許容秒数）、`RESET_SECONDS = 30.0`（`empty` がこれだけ続いたら直ったとみなす）、`RETRY_SECONDS = 60.0`（送信失敗後の再送の間隔）。
- 時刻は拡張の呼び出しに渡る `tick`（`view.tick`・`on_camera_frame` の `tick`。`Clock.monotonic` の値）だけで測る。
- 通知の本文に映像やカメラの URL を入れない。リンク先は `/`。
- 状態はメモリー上だけ。台帳・GUI・専用の動画は足さない。
- コメント・docstring・コミットメッセージは日本語。コミットは `feat:`／`docs:` などの Conventional Commits。末尾に `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。
- 各タスクの最後に `uv run ruff check . && uv run ruff format --check . && uv run mypy` も通す。

## Review Focus

1. 犬が離れた直後に戻ってまた離れる（出入りの繰り返し）→ 戻った時点で続き始めた時刻を消し、最後に離れた時刻から数え直す。（Task 3 のテスト `test_dog_returning_restarts_the_count`）
2. 犬が離れた直後の照明の切り替え（`unstable` が秒数未満で収まる）→ 知らせない。（Task 3 `test_short_lighting_change_after_exit_is_not_mischief`）
3. 監視を起動した時点ですでに荒れている（犬を一度も見ていない）→ 知らせない。（Task 3 `test_no_notice_without_seeing_the_dog_leave`）
4. 犬検出の推論に失敗し続けている間 → 何もせず、続き始めた時刻も進めない。（Task 3 `test_inference_error_does_nothing`）
5. カメラの接続の途切れ（`disconnected=True` や `raw is None`）→ トレーの見失いとして数えない。（Task 4 `test_disconnection_is_not_tray_loss`）

---

### Task 1: 設定項目

**Files:**
- Modify: `src/poop_detector/config.py`（`Config` の `sheet_max_ratio` の後、`SETTINGS` の `sheet_max_ratio` の後、`check_monitor_features` の `needs_dog`）
- Modify: `config/config.example.yaml`（`sheet:` セクション）
- Test: `tests/test_config.py`、`tests/test_commands.py`

**Interfaces:**
- Produces: `Config.sheet_mischief: bool = False`、`Config.sheet_mischief_seconds: int = 60`

- [ ] **Step 1: 失敗するテストを書く**

`tests/test_commands.py`（既存の `check_monitor_features` のテストの近く）:

```python
def test_sheet_mischief_enables_dog_detection():
    assert check_monitor_features(Config(sheet_mischief=True)).dog_enabled is True
```

`tests/test_config.py` の範囲のエラーの parametrize に1行足す:

```python
(("sheet: {mischief_seconds: 5}\n", r"sheet.mischief_seconds は10〜600 の整数"),)
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/test_commands.py tests/test_config.py -v`
Expected: FAIL（`Config` に `sheet_mischief` がない）

- [ ] **Step 3: 実装する**

- `Config` に2つの項目を足す。
- `SETTINGS` に2行足す。説明は `"true または false（シートを荒らされたら知らせる。犬の検出が必要。実験的）"` と `"10〜600 の整数（犬がいないのに大きな変化が続いたら知らせるまでの秒数）"`。検証は `_always` と `_number(10, 600)`。
- `needs_dog` に `or config.sheet_mischief` を足し、ログの文言に「シートのイタズラ検知」を加える。
- `config/config.example.yaml` の `sheet:` に `mischief: false` と `mischief_seconds: 60` を、行末コメント付きで足す（`test_example_config_has_every_setting_and_loads_without_warnings` が全項目を求める）。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/test_commands.py tests/test_config.py -v`
Expected: PASS

- [ ] **Step 5: コミット**

```bash
git add src/poop_detector/config.py config/config.example.yaml tests/test_config.py tests/test_commands.py
git commit -m "feat: シートのイタズラ検知の設定を追加"
```

---

### Task 2: 通知の文面

**Files:**
- Modify: `src/poop_detector/notifications.py`（`send_sheet_due` の後）
- Modify: `src/poop_detector/features/monitoring.py:40-52`（`MonitorNotifier`）
- Test: `tests/test_sheet_mischief.py`（新規）

**Interfaces:**
- Produces: `ToiletNotifier.send_sheet_mischief(self) -> bool`。`MonitorNotifier` にも同じ宣言を足す。`FanOutNotifier`・`WebPushNotifier` は `ToiletNotifier` の派生なので、そのまま送れる。

- [ ] **Step 1: 失敗するテストを書く**

`tests/test_sheet_mischief.py` に、`tests/test_sheet_wear.py` の `Messages`（`_deliver` で `(message, path)` を溜める `ToiletNotifier`）と同じ補助を置き:

```python
def test_mischief_message_asks_to_check_the_sheet():
    notifier = Messages()
    assert notifier.send_sheet_mischief()
    message, path = notifier.messages[0]
    assert (
        message
        == "ポチのトイレのシートが荒らされたようです。誤食しないよう、シートを確認してください。"
    )
    assert path == "/"
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -v`
Expected: FAIL（`send_sheet_mischief` がない）

- [ ] **Step 3: `send_sheet_mischief(self) -> bool` を実装する**

本文は `f"{self.owner}トイレのシートが荒らされたようです。誤食しないよう、シートを確認してください。"`、`self._display(message, path="/")` で送る。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -v && uv run mypy`
Expected: PASS

- [ ] **Step 5: コミット**

```bash
git add src/poop_detector/notifications.py src/poop_detector/features/monitoring.py tests/test_sheet_mischief.py
git commit -m "feat: シートのイタズラの通知文面を追加"
```

---

### Task 3: 犬が離れた後の荒れの判断

**Files:**
- Create: `src/poop_detector/experimental/sheet_mischief.py`
- Test: `tests/test_sheet_mischief.py`

**Interfaces:**
- Consumes: `Config.sheet_mischief_seconds`、`Config.occupied_ratio`（Task 1）、`send_sheet_mischief() -> bool`（Task 2）、`features.dog.DogState`、`detection.monitoring.FrameView`・`MonitorExtension`
- Produces:

```python
START_WINDOW = 30.0
RESET_SECONDS = 30.0
RETRY_SECONDS = 60.0


class MischiefNotifier(Protocol):
    def send_sheet_mischief(self) -> bool: ...


class DogStateSource(Protocol):
    state: DogState | None  # DogExtension がこれを満たす


class SheetMischiefExtension(MonitorExtension):
    def __init__(self, dog: DogStateSource, config: Config, notifier: MischiefNotifier) -> None: ...
    def on_frame(self, view: FrameView) -> None: ...
    def on_interrupt(self) -> None: ...
```

- [ ] **Step 1: 失敗するテストを書く**

補助：`frame_at(kind, score, tick)` が `FrameView(raw=img, frame=img, crop=img, valid_mask=None, observation=Observation(kind, score), tick=tick)` を返す（`img = np.zeros((4, 4, 3), np.uint8)`）。犬は `SimpleNamespace(state=DogState(present=..., on_roi=..., transition=None, boxes=[], inference_ms=0.0, error=...))` で差し替え、テストの途中で `dog.state` を書き換える。通知は `send_sheet_mischief` の呼び出しを数え、`accept` を返す偽物。`Config(sheet_mischief=True, sheet_mischief_seconds=60)`。補助 `run(ext, dog, steps)` は `(on_roi, kind, score, tick)` の列を順に流す。

テスト（いずれも1秒刻みで流す）:

- `test_mess_left_after_dog_exit_is_notified_once`：犬がトレーにいる（0〜9秒）→ 離れて `occupied`・`score=0.5` が続く（10〜80秒）→ 送信1回（70秒の時点で送り、その後は送らない）。
- `test_change_starting_long_after_exit_is_ignored`：10秒に離れ、`empty` が 10〜49秒、`occupied` 0.5 が 50〜200秒 → 送信0回（`START_WINDOW` 超え）。
- `test_small_edge_occupied_is_not_mischief`：離れた後 `occupied`・`score=0.05`（`< occupied_ratio`）が続く → 送信0回。
- `test_unstable_counts_as_large_change`：離れた後 `unstable`・`score=0.9` が 61秒 → 送信1回。
- `test_dog_on_tray_never_notifies`：`on_roi=True` のまま `occupied` が 300秒 → 送信0回。
- `test_fixed_sheet_rearms_for_next_mischief`：1回目を送った後、`empty` を 30秒（`RESET_SECONDS`）→ 犬が乗って離れ、また荒れる → 合計2回。`empty` が 29秒だけでは2回目を送らないことも確かめる。
- `test_failed_send_retries_after_interval`：`accept=False` で送る → 次の 59秒は再送しない → 60秒後に再送（`RETRY_SECONDS`）。成功したらそれ以上送らない。
- `test_interrupt_resets_start_but_keeps_notified`：荒れて 30秒 → `on_interrupt()` → 続きのフレームで、数え直しになり 60秒たつまで送らない。送った後に `on_interrupt()` しても、`empty` が続くまで再送しない。
- Review Focus 1 `test_dog_returning_restarts_the_count`：10秒に離れ荒れる → 40秒に `on_roi=True` → 45秒に再び離れ荒れる → 送信は 105秒（45＋60）で1回。それより前は0回。
- Review Focus 2 `test_short_lighting_change_after_exit_is_not_mischief`：離れた後 `unstable` 0.9 が 20秒 → `empty` → 送信0回。
- Review Focus 3 `test_no_notice_without_seeing_the_dog_leave`：`on_roi=False` のまま最初から `occupied` 0.5 が 300秒 → 送信0回。
- Review Focus 4 `test_inference_error_does_nothing`：離れた後、`error=True`（`on_roi=False`）で `occupied` 0.5 が 120秒 → 送信0回。`dog.state is None` でも例外を出さず送信0回。

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -v`
Expected: FAIL（モジュールがない）

- [ ] **Step 3: `SheetMischiefExtension` を実装する**

状態は `last_on_roi: float | None`（犬がトレーに重なっていた最後の tick）、`since: float | None`（大きな変化が続き始めた tick）、`empty_since: float | None`、`notified: bool`、`attempted_at: float | None`。

`on_frame` の順序（設計書「判断の流れ」）:
1. `state is None` か `state.error` → 何もしない。
2. `state.on_roi` → `last_on_roi = tick`、`since = None`、`empty_since = None` にして終わる。
3. 大きな変化なら `since` が空のときだけ `tick` を入れる。そうでなければ `since = None`。`kind == "empty"` なら `empty_since` を（空なら）入れ、`tick - empty_since >= RESET_SECONDS` で `notified = False`。`empty` 以外なら `empty_since = None`。
4. `notified` でなく、`since` があり、`last_on_roi` があって `since - last_on_roi <= START_WINDOW`、`tick - since >= config.sheet_mischief_seconds`、`attempted_at` が空か `tick - attempted_at >= RETRY_SECONDS` なら送る。`attempted_at = tick`、成功なら `notified = True` と INFO ログ（続いた秒数と `score`）。

`on_interrupt` は `since` と `empty_since` を消す（`notified`・`last_on_roi` は残す）。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -v && uv run mypy`
Expected: PASS

- [ ] **Step 5: コミット**

```bash
git add src/poop_detector/experimental/sheet_mischief.py tests/test_sheet_mischief.py
git commit -m "feat: 犬が離れた後もトイレシートが荒れたままなら知らせる"
```

---

### Task 4: トレーを見失い続けた場合

**Files:**
- Modify: `src/poop_detector/experimental/sheet_mischief.py`
- Test: `tests/test_sheet_mischief.py`

**Interfaces:**
- Consumes: Task 3 の `SheetMischiefExtension` と状態
- Produces: `SheetMischiefExtension.on_camera_frame(self, raw: Frame | None, disconnected: bool, tick: float) -> None`

- [ ] **Step 1: 失敗するテストを書く**

- `test_tray_lost_for_seconds_is_notified`：`on_frame` を 0〜9秒流した後、`on_camera_frame(img, False, t)` と `on_interrupt()` だけを 10〜80秒流す → 送信1回（70秒の時点）。
- `test_tray_lost_from_start_is_notified`：最初から `on_camera_frame(img, False, t)` だけを 0〜70秒 → 送信1回（犬の条件は付けない）。
- `test_tray_found_again_resets_loss`：見失いが 50秒 → `on_frame` が1回届く → また見失いが 50秒 → 送信0回。
- `test_tray_loss_notice_rearms_after_sheet_fixed`：見失いで送った後、`on_frame` の `empty` が 30秒続くまで再送しない。続いた後にまた見失いが 60秒 → 2回目を送る。
- Review Focus 5 `test_disconnection_is_not_tray_loss`：`on_camera_frame(None, True, t)` と `on_camera_frame(None, False, t)` を 120秒 → 送信0回。途切れの後に映像が戻ったら、そこから数え直す（戻ってから 59秒では送らない）。

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -k tray -v`
Expected: FAIL

- [ ] **Step 3: `on_camera_frame` を実装する**

`raw is None or disconnected` のときは `lost_since = None` にして終わる。それ以外は、`lost_since` が空なら `tick` を入れる。`on_frame` は最初に `lost_since = None` にする（位置合わせが成功した）。`on_camera_frame` は同じ tick の `on_frame` より先に呼ばれるので、成功したフレームでは `on_frame` がすぐ消す。判定は `on_camera_frame` の中で、`tick - lost_since >= config.sheet_mischief_seconds` かつ未通知・再送の間隔を満たせば、Task 3 と同じ送信の処理を使う（送信と `attempted_at`・`notified` の更新は1つの非公開メソッドにまとめる）。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -v && uv run mypy`
Expected: PASS

- [ ] **Step 5: コミット**

```bash
git add src/poop_detector/experimental/sheet_mischief.py tests/test_sheet_mischief.py
git commit -m "feat: トレーを見失い続けたらシートのイタズラとして知らせる"
```

---

### Task 5: 監視への組み込みと文書

**Files:**
- Modify: `src/poop_detector/features/monitoring.py`（`standard_extensions` の `DogExtension` を加えた直後）
- Modify: `docs/detection.md`（「シートの交換どきを知らせる」の後に節を足す）、`docs/architecture.md`（拡張の表に1行、`experimental/` の一覧に `sheet_mischief.py`）、`README.md`（機能表の実験的の行）
- Test: `tests/test_sheet_mischief.py`

**Interfaces:**
- Consumes: Task 1〜4 のすべて

- [ ] **Step 1: 失敗するテストを書く**

`tests/test_away_digest.py:141` の `standard_extensions` のテストと同じ呼び方で:

```python
def test_standard_extensions_add_mischief_after_dog(tmp_path):
    config = Config(
        data_dir=str(tmp_path),
        sheet_mischief=True,
        sheet_enabled=False,
        digest_enabled=False,
        night_enabled=False,
    )
    built = standard_extensions(
        ROI(0, 0, 1, 1), FRAME, config, Notifier(), None, dog_observer=FakeObserver()
    )
    kinds = [type(e).__name__ for e in built]
    assert kinds.index("SheetMischiefExtension") == kinds.index("DogExtension") + 1
    assert built[kinds.index("SheetMischiefExtension")].dog is built[kinds.index("DogExtension")]


def test_standard_extensions_skip_mischief_by_default(
    tmp_path,
): ...  # sheet_mischief=False なら SheetMischiefExtension がない
```

`FakeObserver` は `DogObserver` の代わりの最小の偽物（`DogExtension` の生成に足りればよい。既存テストに偽物があれば使う）。

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/test_sheet_mischief.py -k standard_extensions -v`
Expected: FAIL

- [ ] **Step 3: 組み込む**

`if config.sheet_mischief:` で `from ..experimental.sheet_mischief import SheetMischiefExtension` を遅延 import し、`extensions.append(SheetMischiefExtension(dog, config, notifier))`。`ReentryExtension` より前に置く。

- [ ] **Step 4: 文書を更新する**

- `docs/detection.md` に「## シートを荒らされたら知らせる（実験的）」：犬が離れてから30秒以内に始まった大きな変化（監視範囲の `occupied_ratio` 以上か広範囲の変動）が `sheet.mischief_seconds` 続いたら一度だけ知らせること、トレーを見失い続けた場合、直ったとみなす条件、設計書の「分かっている限界」の3点。
- `docs/architecture.md` の拡張の表に `SheetMischiefExtension`｜`sheet.mischief`｜内容を1行。
- `README.md` の機能表に「実験的｜トイレシートのイタズラの通知｜`sheet.mischief`｜犬の検出が必要。角だけ引き出された場合は知らせない。精度は確かめていない｜[判定の仕組み](docs/detection.md#シートを荒らされたら知らせる実験的)」。

- [ ] **Step 5: 全体を確かめる**

Run: `uv run pytest --cov && uv run ruff check . && uv run ruff format --check . && uv run mypy && git diff --check`
Expected: すべて通る。カバレッジが `fail_under`（95.85）より上がっていれば、`pyproject.toml` の `fail_under` を実測に合わせて引き上げる。

- [ ] **Step 6: コミット**

```bash
git add src/poop_detector/features/monitoring.py docs/ README.md tests/test_sheet_mischief.py pyproject.toml
git commit -m "feat: シートのイタズラ検知を監視に組み込み、文書を更新"
```
