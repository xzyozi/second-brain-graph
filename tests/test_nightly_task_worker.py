#!/usr/bin/env python3
"""tests/test_nightly_task_worker.py - nightly_task_worker の単体テスト."""

from __future__ import annotations

import datetime
import logging
import signal
import threading
from pathlib import Path

import pytest

from tools import nightly_task_worker
from tools.workspace.github_issues import use_issue_fixture


def test_load_config_valid_toml(tmp_path: Path) -> None:
    """TOML 設定ファイルが正しくロードされることを検証する."""
    cfg_file = tmp_path / "test_config.toml"
    cfg_content = """
    version = "1.0"
    enabled = true
    max_tasks_per_run = 2
    target_projects = ["all"]

    [loop]
    enabled = true
    mode = "daily"
    daily_times = ["03:00", "12:00"]
    interval_seconds = 1800

    [task_selection]
    require_label = "stage:ready"
    skip_blocked = true

    [execution]
    create_draft_pr = true
    auto_stash = true
    timeout_seconds = 300
    """
    cfg_file.write_text(cfg_content, encoding="utf-8")

    config = nightly_task_worker.load_config(cfg_file)
    assert config["version"] == "1.0"
    assert config["enabled"] is True
    assert config["max_tasks_per_run"] == 2
    assert config["loop"]["enabled"] is True
    assert config["loop"]["mode"] == "daily"
    assert config["loop"]["daily_times"] == ["03:00", "12:00"]
    assert config["task_selection"]["require_label"] == "stage:ready"
    assert config["execution"]["timeout_seconds"] == 300


def test_collect_issue_candidates(tmp_path: Path) -> None:
    """GitHub Issues から stage:ready タスクのみが抽出され優先度スコア順に計算されることを検証する."""
    fixture_issues = {
        "xzyozi/clip_watcher": [
            {
                "number": 101,
                "title": "Task Ideation",
                "body": "",
                "state": "OPEN",
                "labels": [{"name": "stage:ideation"}, {"name": "priority:high"}],
            },
            {
                "number": 102,
                "title": "Task Ready High",
                "body": "<!-- added:2026-09-01 -->",
                "state": "OPEN",
                "labels": [{"name": "stage:ready"}, {"name": "priority:high"}],
            },
            {
                "number": 103,
                "title": "Task Ready Medium",
                "body": "<!-- added:2026-09-20 -->",
                "state": "OPEN",
                "labels": [{"name": "stage:ready"}, {"name": "priority:medium"}],
            },
            {
                "number": 104,
                "title": "Task Completed",
                "body": "",
                "state": "CLOSED",
                "labels": [{"name": "stage:done"}, {"name": "priority:critical"}],
            },
            {
                "number": 105,
                "title": "Task Blocked by open issue",
                "body": "Depends on: #102",
                "state": "OPEN",
                "labels": [{"name": "stage:ready"}, {"name": "priority:critical"}],
            },
            {
                "number": 106,
                "title": "Task Blocked by closed issue",
                "body": "Depends on: #104",
                "state": "OPEN",
                "labels": [{"name": "stage:ready"}, {"name": "priority:low"}],
            },
        ]
    }

    with use_issue_fixture(fixture_issues):
        candidates = nightly_task_worker.collect_issue_candidates(
            repo="xzyozi/clip_watcher",
            project_key="CW",
            project_name="clip_watcher",
            satellite_dir=tmp_path,
            require_label="stage:ready",
            skip_blocked=True,
            today=datetime.date(2026, 9, 25),
        )

    # CW-0101 (ideation), CW-0104 (completed), CW-0105 (blocked by open #102) は除外
    # CW-0106 は完了済み #104 依存なので候補に含まれる
    assert len(candidates) == 3
    task_ids = [c.task_id for c in candidates]
    assert task_ids == ["CW-0102", "CW-0103", "CW-0106"]

    # CW-0102 (high) のスコアが CW-0103 (medium) より高いこと
    assert candidates[0].score > candidates[1].score


def test_select_best_task_cap(tmp_path: Path) -> None:
    """複数候補から max_tasks 件数で正しく上位のみが選定されることを検証する."""
    c1 = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="CW",
        project_name="clip_watcher",
        satellite_dir=tmp_path,
        title="Title 1",
        priority="medium",
        score=50.0,
        stage="ready",
        issue_num=101,
        line_raw="",
    )
    c2 = nightly_task_worker.CandidateTask(
        task_id="T2",
        project_key="CW",
        project_name="clip_watcher",
        satellite_dir=tmp_path,
        title="Title 2",
        priority="high",
        score=85.0,
        stage="ready",
        issue_num=102,
        line_raw="",
    )

    # 上限 1 件
    best = nightly_task_worker.select_best_task([c1, c2], max_tasks=1)
    assert len(best) == 1
    assert best[0].task_id == "T2"

    # 上限 2 件
    best_two = nightly_task_worker.select_best_task([c1, c2], max_tasks=2)
    assert len(best_two) == 2
    assert best_two[0].task_id == "T2"
    assert best_two[1].task_id == "T1"


def test_normalize_daily_times() -> None:
    """時刻指定文字列やリストの正規化を検証する."""
    # 単一文字列
    assert nightly_task_worker.normalize_daily_times("03:00") == ["03:00"]
    # カンマ区切り
    assert nightly_task_worker.normalize_daily_times("12:00, 03:00") == ["03:00", "12:00"]
    # リスト形式（ソート＆重複排除）
    assert nightly_task_worker.normalize_daily_times(["18:00", "03:00", "12:00", "03:00"]) == [
        "03:00",
        "12:00",
        "18:00",
    ]
    # 空値フォールバック
    assert nightly_task_worker.normalize_daily_times([]) == ["03:00"]

    # フォーマット異常は ValueError
    with pytest.raises(ValueError):
        nightly_task_worker.normalize_daily_times("25:00")
    with pytest.raises(ValueError):
        nightly_task_worker.normalize_daily_times("12:60")
    with pytest.raises(ValueError):
        nightly_task_worker.normalize_daily_times("invalid")


def test_get_next_target_time_multiple_schedules() -> None:
    """複数断面から直近の目標時刻と待機秒数が正しく算出されることを検証する."""
    base_times = ["03:00", "12:00", "18:00"]

    # 1. 現在時刻が 10:00 の場合 -> 直近断面は 12:00 (差分 2時間 = 7200秒)
    now_10am = datetime.datetime(2026, 9, 30, 10, 0, 0)
    wait_secs, next_time = nightly_task_worker.get_next_target_time(base_times, now=now_10am)
    assert next_time == "12:00"
    assert wait_secs == pytest.approx(7200.0)

    # 2. 現在時刻が 15:30 の場合 -> 直近断面は 18:00 (差分 2.5時間 = 9000秒)
    now_330pm = datetime.datetime(2026, 9, 30, 15, 30, 0)
    wait_secs, next_time = nightly_task_worker.get_next_target_time(base_times, now=now_330pm)
    assert next_time == "18:00"
    assert wait_secs == pytest.approx(9000.0)

    # 3. 現在時刻が 22:00 の場合（本日分終了） -> 直近断面は翌日の 03:00 (差分 5時間 = 18000秒)
    now_10pm = datetime.datetime(2026, 9, 30, 22, 0, 0)
    wait_secs, next_time = nightly_task_worker.get_next_target_time(base_times, now=now_10pm)
    assert next_time == "03:00"
    assert wait_secs == pytest.approx(18000.0)


def test_calculate_sleep_seconds_until_backward_compatible() -> None:
    """単一時刻指定に対する calculate_sleep_seconds_until の後方互換性を検証する."""
    base_time = datetime.datetime(2026, 9, 30, 10, 0, 0)
    secs = nightly_task_worker.calculate_sleep_seconds_until("11:30", now=base_time)
    assert secs == pytest.approx(5400.0)

    secs_next_day = nightly_task_worker.calculate_sleep_seconds_until("03:00", now=base_time)
    assert secs_next_day == pytest.approx(17 * 3600.0)


def test_interruptible_sleep() -> None:
    """interruptible_sleep が指定短時間で安全に終了することを検証する."""
    stop_event = threading.Event()
    result = nightly_task_worker.interruptible_sleep(0.05, stop_event, check_interval=0.01)
    assert result is True


def test_interruptible_sleep_returns_false_when_stop_event_is_set() -> None:
    """停止イベントが設定済みなら待機せず False を返すことを検証する."""
    stop_event = threading.Event()
    stop_event.set()

    result = nightly_task_worker.interruptible_sleep(60.0, stop_event)

    assert result is False


def test_main_disabled_config(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """enabled = false の設定時に即座に 0 終了することを検証する."""
    cfg_file = tmp_path / "disabled_config.toml"
    cfg_file.write_text("enabled = false\n", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(["--config", str(cfg_file)])

    assert exit_code == 0
    assert "ワンショットモード終了理由 (Exit Reason): disabled" in caplog.text


def test_main_dry_run_with_no_tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """対象タスクが存在しない場合の正常終了を検証する."""
    cfg_file = tmp_path / "test_config.toml"
    cfg_file.write_text("enabled = true\nmax_tasks_per_run = 1\n", encoding="utf-8")

    monkeypatch.setattr(nightly_task_worker, "load_project_registry", lambda root: {"projects": {}})

    exit_code = nightly_task_worker.main(["--config", str(cfg_file), "--dry-run"])
    assert exit_code == 0


def test_run_loop_with_max_iterations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """自己ループモードが max_iterations の指定回数で安全終了することを検証する."""
    cfg_file = tmp_path / "loop_config.toml"
    cfg_content = """
    version = "1.0"
    enabled = true
    max_tasks_per_run = 1
    target_projects = ["all"]

    [loop]
    enabled = true
    mode = "interval"
    interval_seconds = 0
    """
    cfg_file.write_text(cfg_content, encoding="utf-8")

    monkeypatch.setattr(nightly_task_worker, "load_project_registry", lambda root: {"projects": {}})

    cycle_count = 0

    def mock_cycle(
        root: Path,
        config: dict,
        opts: object,
        stop_event: threading.Event | None = None,
    ) -> int:
        nonlocal cycle_count
        cycle_count += 1
        return 0

    monkeypatch.setattr(nightly_task_worker, "run_batch_cycle", mock_cycle)

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(
            [
                "--config",
                str(cfg_file),
                "--loop",
                "--loop-mode",
                "interval",
                "--interval",
                "0",
                "--max-iterations",
                "3",
            ]
        )

    assert exit_code == 0
    assert cycle_count == 3
    assert "終了理由 (Exit Reason): max_iterations" in caplog.text


def test_run_loop_stops_after_safety_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """安全停止イベントが設定された周回後に次の周回を開始しない。"""
    cfg_file = tmp_path / "safety_loop_config.toml"
    cfg_file.write_text(
        'enabled = true\n[loop]\nenabled = true\nmode = "interval"\ninterval_seconds = 0\n',
        encoding="utf-8",
    )

    cycle_count = 0

    def mock_cycle(
        root: Path,
        config: dict,
        opts: object,
        stop_event: threading.Event | None = None,
    ) -> int:
        nonlocal cycle_count
        cycle_count += 1
        assert stop_event is not None
        stop_event.set()
        return 0

    monkeypatch.setattr(nightly_task_worker, "run_batch_cycle", mock_cycle)

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(
            [
                "--config",
                str(cfg_file),
                "--loop",
                "--loop-mode",
                "interval",
                "--interval",
                "0",
            ]
        )

    assert exit_code == 0
    assert cycle_count == 1
    assert "終了理由 (Exit Reason): stop_event" in caplog.text


def test_run_loop_logs_daily_boundary_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """daily 待機の正常満了時に到達断面と次周回番号をログすることを検証する."""
    cfg_file = tmp_path / "daily_loop_config.toml"
    cfg_file.write_text(
        'enabled = true\n[loop]\nenabled = true\nmode = "daily"\n',
        encoding="utf-8",
    )

    cycle_count = 0

    def mock_cycle(
        root: Path,
        config: dict,
        opts: object,
        stop_event: threading.Event | None = None,
    ) -> int:
        nonlocal cycle_count
        cycle_count += 1
        return 0

    monkeypatch.setattr(nightly_task_worker, "run_batch_cycle", mock_cycle)
    monkeypatch.setattr(
        nightly_task_worker,
        "get_next_target_time",
        lambda target_times: (0.0, "18:00"),
    )

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(
            [
                "--config",
                str(cfg_file),
                "--loop",
                "--loop-mode",
                "daily",
                "--daily-times",
                "18:00",
                "--max-iterations",
                "2",
            ]
        )

    assert exit_code == 0
    assert cycle_count == 2
    assert "指定断面時刻 (18:00) に到達しました。周回 #2 を開始します。" in caplog.text
    assert "終了理由 (Exit Reason): max_iterations" in caplog.text


def test_run_loop_enabled_false_exits_without_batch_or_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ループ中に enabled=false を検知したら処理・待機せず終了することを検証する."""
    cfg_file = tmp_path / "disabled_loop_config.toml"
    cfg_file.write_text(
        'enabled = false\n[loop]\nenabled = true\nmode = "interval"\ninterval_seconds = 3600\n',
        encoding="utf-8",
    )

    def fail_cycle(root: Path, config: dict, opts: object) -> int:
        raise AssertionError("enabled=false の設定でバッチを実行してはいけません")

    def fail_sleep(*args: object, **kwargs: object) -> bool:
        raise AssertionError("enabled=false の設定で待機してはいけません")

    monkeypatch.setattr(nightly_task_worker, "run_batch_cycle", fail_cycle)
    monkeypatch.setattr(nightly_task_worker, "interruptible_sleep", fail_sleep)

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(["--config", str(cfg_file), "--loop"])

    assert exit_code == 0
    assert "終了理由 (Exit Reason): disabled" in caplog.text


def test_run_loop_keyboard_interrupt_logs_exit_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """待機中の KeyboardInterrupt を捕捉して終了理由を記録することを検証する."""
    cfg_file = tmp_path / "interrupt_loop_config.toml"
    cfg_file.write_text(
        'enabled = true\n[loop]\nenabled = true\nmode = "interval"\ninterval_seconds = 1\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        nightly_task_worker,
        "run_batch_cycle",
        lambda root, config, opts, stop_event=None: 0,
    )

    def raise_keyboard_interrupt(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(nightly_task_worker, "interruptible_sleep", raise_keyboard_interrupt)

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(["--config", str(cfg_file), "--loop"])

    assert exit_code == 0
    assert "ユーザー割り込み (Ctrl+C) を検知しました。安全に停止します。" in caplog.text
    assert "終了理由 (Exit Reason): keyboard_interrupt" in caplog.text


def test_windows_does_not_register_sigterm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Windows では SIGINT のみを登録し SIGTERM を登録しないことを検証する."""
    cfg_file = tmp_path / "windows_loop_config.toml"
    cfg_file.write_text(
        'enabled = true\n[loop]\nenabled = true\nmode = "interval"\ninterval_seconds = 0\n',
        encoding="utf-8",
    )

    registered_signals: list[int] = []

    def fake_signal(signum: int, handler: object) -> object:
        registered_signals.append(signum)
        return signal.SIG_DFL

    monkeypatch.setattr(nightly_task_worker.sys, "platform", "win32")
    monkeypatch.setattr(nightly_task_worker.signal, "signal", fake_signal)
    monkeypatch.setattr(
        nightly_task_worker,
        "run_batch_cycle",
        lambda root, config, opts, stop_event=None: 0,
    )

    with caplog.at_level(logging.INFO, logger="nightly_worker"):
        exit_code = nightly_task_worker.main(
            ["--config", str(cfg_file), "--loop", "--max-iterations", "1"]
        )

    assert exit_code == 0
    assert signal.SIGINT in registered_signals
    assert signal.SIGTERM not in registered_signals
    assert "終了理由 (Exit Reason): max_iterations" in caplog.text


def test_run_with_tree_kill_terminates_grandchild(tmp_path: Path) -> None:
    """タイムアウト時に孫プロセスも終了することを検証する (Issue #105)."""
    import subprocess
    import sys
    import time

    marker = tmp_path / "grandchild_done.txt"
    grandchild_code = (
        f"import time, pathlib; time.sleep(4); pathlib.Path({str(marker)!r}).write_text('x')"
    )
    child_code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        "time.sleep(60)"
    )

    with pytest.raises(subprocess.TimeoutExpired):
        nightly_task_worker._run_with_tree_kill(
            [sys.executable, "-c", child_code], cwd=tmp_path, timeout=1
        )

    time.sleep(5)
    assert not marker.exists()


def test_run_with_tree_kill_returns_exit_code(tmp_path: Path) -> None:
    """正常終了・異常終了の終了コードが従来どおり返ることを検証する."""
    import sys

    ok = nightly_task_worker._run_with_tree_kill(
        [sys.executable, "-c", "raise SystemExit(0)"], cwd=tmp_path, timeout=30
    )
    ng = nightly_task_worker._run_with_tree_kill(
        [sys.executable, "-c", "raise SystemExit(3)"], cwd=tmp_path, timeout=30
    )
    assert ok.returncode == 0
    assert ng.returncode == 3


def test_get_task_error_category(tmp_path: Path) -> None:
    """state.json から error_category が取得できることを検証する."""
    task = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="TEST_PROJ",
        project_name="test_proj",
        satellite_dir=tmp_path / "satellite",
        title="Title",
        priority="high",
        score=100.0,
        stage="ready",
        issue_num=101,
        line_raw="",
    )

    # 1. どちらも存在しない場合
    assert nightly_task_worker.get_task_error_category(tmp_path, task) is None

    # 2. satellite_dir/docs/state.json に存在する場合
    state_file = task.satellite_dir / "docs" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"error_category": "AGY_AUTH"}', encoding="utf-8")
    assert nightly_task_worker.get_task_error_category(tmp_path, task) == "AGY_AUTH"

    # 3. tools/.cache/projects/<KEY>/state.json の対象Issueエントリを最優先する
    cache_state = tmp_path / "tools" / ".cache" / "projects" / "TEST_PROJ" / "state.json"
    cache_state.parent.mkdir(parents=True, exist_ok=True)
    cache_state.write_text('{"T1": {"error_category": "AGY_QUOTA"}}', encoding="utf-8")
    assert nightly_task_worker.get_task_error_category(tmp_path, task) == "AGY_QUOTA"

    # 4. cacheに対象エントリがない場合は旧metadataパスへフォールバックする
    cache_state.write_text('{"OTHER": {"error_category": "SYSTEM_ERROR"}}', encoding="utf-8")
    meta_state = tmp_path / "metadata" / "projects" / "TEST_PROJ" / "state.json"
    meta_state.parent.mkdir(parents=True, exist_ok=True)
    meta_state.write_text('{"error_category": "AGY_QUOTA"}', encoding="utf-8")
    assert nightly_task_worker.get_task_error_category(tmp_path, task) == "AGY_QUOTA"


def test_run_batch_cycle_aborts_on_consecutive_auth_quota_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """agy 認証・クォータエラーが連続した場合にバッチ実行が中断されることを検証する."""
    # プロジェクトレジストリ作成
    reg_file = tmp_path / "metadata" / ".project-registry.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text('{"projects": {"P1": {"name": "p1", "dir": "p1"}}}', encoding="utf-8")

    task1 = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 1",
        priority="high",
        score=100.0,
        stage="ready",
        issue_num=1,
        line_raw="",
    )
    task2 = nightly_task_worker.CandidateTask(
        task_id="T2",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 2",
        priority="high",
        score=90.0,
        stage="ready",
        issue_num=2,
        line_raw="",
    )
    task3 = nightly_task_worker.CandidateTask(
        task_id="T3",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 3",
        priority="high",
        score=80.0,
        stage="ready",
        issue_num=3,
        line_raw="",
    )

    monkeypatch.setattr(
        nightly_task_worker, "collect_issue_candidates", lambda **kwargs: [task1, task2, task3]
    )

    executed_tasks: list[str] = []

    def fake_execute(
        root: Path, task: nightly_task_worker.CandidateTask, cfg: dict, dry_run: bool = False
    ) -> bool:
        executed_tasks.append(task.task_id)
        return False

    monkeypatch.setattr(nightly_task_worker, "execute_autonomous_task", fake_execute)
    monkeypatch.setattr(
        nightly_task_worker, "get_task_error_category", lambda root, task: "AGY_QUOTA"
    )

    config: dict = {
        "enabled": True,
        "max_tasks_per_run": 5,
        "target_projects": ["all"],
        "execution": {
            "max_consecutive_auth_quota_failures": 2,
        },
    }
    opts = nightly_task_worker.parse_args([])

    with caplog.at_level(logging.WARNING, logger="nightly_worker"):
        success = nightly_task_worker.run_batch_cycle(tmp_path, config, opts)

    assert success == 0
    # 2回失敗した時点で中断されたため、T1 と T2 のみ実行され T3 は実行されない
    assert executed_tasks == ["T1", "T2"]
    assert "agy の認証・クォータ・ポリシー拒否 (AGY_QUOTA) が 2 回連続したため" in caplog.text


def test_run_batch_cycle_stops_on_consecutive_policy_denied_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """AGY_POLICY_DENIED が連続上限回数発生した場合、後続タスクを安全停止する。"""
    reg_file = tmp_path / "metadata" / ".project-registry.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text('{"projects": {"P1": {"name": "p1", "dir": "p1"}}}', encoding="utf-8")

    task1 = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 1",
        priority="high",
        score=100.0,
        stage="ready",
        issue_num=1,
        line_raw="",
    )
    task2 = nightly_task_worker.CandidateTask(
        task_id="T2",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 2",
        priority="high",
        score=90.0,
        stage="ready",
        issue_num=2,
        line_raw="",
    )
    task3 = nightly_task_worker.CandidateTask(
        task_id="T3",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 3",
        priority="high",
        score=80.0,
        stage="ready",
        issue_num=3,
        line_raw="",
    )

    monkeypatch.setattr(
        nightly_task_worker, "collect_issue_candidates", lambda **kwargs: [task1, task2, task3]
    )

    executed_tasks: list[str] = []

    def fake_execute(
        root: Path, task: nightly_task_worker.CandidateTask, cfg: dict, dry_run: bool = False
    ) -> bool:
        executed_tasks.append(task.task_id)
        return False

    monkeypatch.setattr(nightly_task_worker, "execute_autonomous_task", fake_execute)
    monkeypatch.setattr(
        nightly_task_worker, "get_task_error_category", lambda root, task: "AGY_POLICY_DENIED"
    )

    config: dict = {
        "enabled": True,
        "max_tasks_per_run": 5,
        "target_projects": ["all"],
        "execution": {
            "max_consecutive_auth_quota_failures": 2,
        },
    }
    opts = nightly_task_worker.parse_args([])

    with caplog.at_level(logging.WARNING, logger="nightly_worker"):
        success = nightly_task_worker.run_batch_cycle(tmp_path, config, opts)

    assert success == 0
    assert executed_tasks == ["T1", "T2"]
    assert (
        "agy の認証・クォータ・ポリシー拒否 (AGY_POLICY_DENIED) が 2 回連続したため" in caplog.text
    )


def test_run_batch_cycle_skips_when_usage_gate_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """usage gate が不許可を返した場合、新規 Issue を開始せずスキップすることを検証する (Issue #154)."""
    from tools.backends.agy_usage import UsageGateDecision

    reg_file = tmp_path / "metadata" / ".project-registry.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text('{"projects": {"P1": {"name": "p1", "dir": "p1"}}}', encoding="utf-8")

    task1 = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 1",
        priority="high",
        score=100.0,
        stage="ready",
        issue_num=1,
        line_raw="",
    )

    monkeypatch.setattr(nightly_task_worker, "collect_issue_candidates", lambda **kwargs: [task1])
    executed_tasks: list[str] = []

    def fake_execute(
        root: Path, task: nightly_task_worker.CandidateTask, cfg: dict, dry_run: bool = False
    ) -> bool:
        executed_tasks.append(task.task_id)
        return True

    monkeypatch.setattr(nightly_task_worker, "execute_autonomous_task", fake_execute)
    monkeypatch.setattr(
        "tools.backends.agy_usage.check_agy_usage_gate",
        lambda **kwargs: UsageGateDecision(
            allowed=False,
            bypassed=False,
            reason="agy quota below threshold (10.0%): gemini-5h=5.0%",
        ),
    )

    config: dict = {
        "enabled": True,
        "max_tasks_per_run": 1,
        "target_projects": ["all"],
        "usage_gate": {
            "enabled": True,
            "min_remaining_fraction": 0.10,
            "target_groups": ["Gemini Models"],
            "timeout_seconds": 30,
        },
    }
    opts = nightly_task_worker.parse_args([])

    with caplog.at_level(logging.WARNING, logger="nightly_worker"):
        success = nightly_task_worker.run_batch_cycle(tmp_path, config, opts)

    assert success == 0
    assert executed_tasks == []
    assert "agy usage gate により新規 Issue 開始をスキップします" in caplog.text


def test_run_batch_cycle_continues_when_usage_gate_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """usage gate が fail-open (bypassed=True) の場合、実行を継続することを検証する (Issue #154)."""
    from tools.backends.agy_usage import UsageGateDecision

    reg_file = tmp_path / "metadata" / ".project-registry.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text('{"projects": {"P1": {"name": "p1", "dir": "p1"}}}', encoding="utf-8")

    task1 = nightly_task_worker.CandidateTask(
        task_id="T1",
        project_key="P1",
        project_name="p1",
        satellite_dir=tmp_path / "p1",
        title="Task 1",
        priority="high",
        score=100.0,
        stage="ready",
        issue_num=1,
        line_raw="",
    )

    monkeypatch.setattr(nightly_task_worker, "collect_issue_candidates", lambda **kwargs: [task1])
    executed_tasks: list[str] = []

    def fake_execute(
        root: Path, task: nightly_task_worker.CandidateTask, cfg: dict, dry_run: bool = False
    ) -> bool:
        executed_tasks.append(task.task_id)
        return True

    monkeypatch.setattr(nightly_task_worker, "execute_autonomous_task", fake_execute)
    monkeypatch.setattr(
        "tools.backends.agy_usage.check_agy_usage_gate",
        lambda **kwargs: UsageGateDecision(
            allowed=True,
            bypassed=True,
            reason="agy usage unavailable (fail-open): timeout",
        ),
    )

    config: dict = {
        "enabled": True,
        "max_tasks_per_run": 1,
        "target_projects": ["all"],
        "usage_gate": {"enabled": True},
    }
    opts = nightly_task_worker.parse_args([])

    with caplog.at_level(logging.WARNING, logger="nightly_worker"):
        success = nightly_task_worker.run_batch_cycle(tmp_path, config, opts)

    assert success == 1
    assert executed_tasks == ["T1"]
    assert "agy usage gate をバイパスして実行を継続します" in caplog.text
