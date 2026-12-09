"""Unit tests for tools/backends/kiro_client.py and kiro_runner.py (ADR 0005).

kiro-cli の実行ファイルは CI に存在しないため、subprocess.Popen をモックして検証する。
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from tools.backends.agy_policy import AgyPolicyDeniedError
from tools.backends.kiro_client import (
    EDIT_AGENT_NAME,
    EDIT_TRUST_TOOLS_ARG,
    TEXT_AGENT_NAME,
    TEXT_TRUST_TOOLS_ARG,
    KiroAuthError,
    KiroError,
    KiroExitError,
    KiroNotFoundError,
    KiroQuotaError,
    KiroTimeoutError,
    classify_kiro_exit,
    resolve_kiro_executable,
    resolve_kiro_model_args,
    run_kiro_in_workdir,
    run_kiro_text,
)
from tools.backends.kiro_runner import KiroRunError, run_kiro_edit

# ---------------------------------------------------------------------------
# resolve_kiro_executable
# ---------------------------------------------------------------------------


def test_resolve_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SBOS_KIRO_EXECUTABLE", "C:/x/kiro-cli.exe")
    assert resolve_kiro_executable() == "C:/x/kiro-cli.exe"


def test_resolve_uses_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SBOS_KIRO_EXECUTABLE", raising=False)
    with patch("shutil.which", return_value="C:/bin/kiro-cli.exe") as which:
        assert resolve_kiro_executable() == "C:/bin/kiro-cli.exe"
        which.assert_called_once_with("kiro-cli")


def test_resolve_not_found_raises_without_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SBOS_KIRO_EXECUTABLE", raising=False)
    with patch("shutil.which", return_value=None):
        with pytest.raises(KiroNotFoundError):
            resolve_kiro_executable()


# ---------------------------------------------------------------------------
# classify_kiro_exit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Error: not logged in", KiroAuthError),
        ("HTTP 401 Unauthorized", KiroAuthError),
        ("Rate limit reached", KiroQuotaError),
        ("status 429 too many requests", KiroQuotaError),
        ("something else broke", KiroExitError),
    ],
)
def test_classify_kiro_exit(message: str, expected: type) -> None:
    err = classify_kiro_exit(message, returncode=1)
    assert type(err) is expected
    assert err.returncode == 1


# ---------------------------------------------------------------------------
# _run_kiro (via run_kiro_text / run_kiro_in_workdir)
# ---------------------------------------------------------------------------


def _fake_proc(returncode: int = 0, stdout: str = "OK", stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate.return_value = (stdout, stderr)
    return proc


@pytest.fixture(autouse=True)
def _allow_policy_and_exe(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("SBOS_KIRO_EXECUTABLE", "kiro-test")
    with patch("tools.backends.kiro_client.authorize_agy_execution") as authz:
        yield authz


def test_text_passes_prompt_via_stdin_and_trusts_no_tools(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc(stdout="answer")) as popen:
        result = run_kiro_text("秘密のプロンプト", cwd=str(tmp_path), timeout=7)

    assert result == "answer"
    cmd = popen.call_args.args[0]
    assert cmd == [
        "kiro-test",
        "chat",
        "--v3",
        "--no-interactive",
        "--agent",
        TEXT_AGENT_NAME,
        TEXT_TRUST_TOOLS_ARG,
    ]
    assert TEXT_TRUST_TOOLS_ARG == "--trust-tools="
    assert "秘密のプロンプト" not in cmd  # コマンドラインに内容を出さない
    assert "--trust-all-tools" not in cmd
    popen.return_value.communicate.assert_called_once_with(input="秘密のプロンプト", timeout=7)
    assert popen.call_args.kwargs["stdin"] == subprocess.PIPE


def test_edit_trusts_only_read_write_tools(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc()) as popen:
        run_kiro_in_workdir("edit", cwd=str(tmp_path))

    cmd = popen.call_args.args[0]
    assert EDIT_TRUST_TOOLS_ARG in cmd
    assert "execute_bash" not in EDIT_TRUST_TOOLS_ARG
    assert popen.call_args.kwargs["cwd"] == str(tmp_path)


def test_edit_requires_cwd() -> None:
    with pytest.raises(ValueError):
        run_kiro_in_workdir("edit", cwd="")


def test_text_requires_cwd() -> None:
    with pytest.raises(ValueError):
        run_kiro_text("p", cwd="")


def test_agent_definition_exists_only_during_run_and_is_removed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    agent_file = tmp_path / ".kiro" / "agents" / f"{TEXT_AGENT_NAME}.md"
    seen: dict[str, bool] = {}

    def fake_popen(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen["during"] = agent_file.is_file()
        seen["no_tools"] = "tools: []" in agent_file.read_text(encoding="utf-8")
        seen["deny_all"] = "capability: all" in agent_file.read_text(encoding="utf-8")
        return _fake_proc()

    with patch("subprocess.Popen", side_effect=fake_popen):
        run_kiro_text("p", cwd=str(tmp_path))

    assert seen == {"during": True, "no_tools": True, "deny_all": True}
    assert not (tmp_path / ".kiro").exists()  # 自分が作ったディレクトリは残さない


def test_edit_agent_denies_shell_and_keeps_existing_kiro_dir(tmp_path) -> None:  # type: ignore[no-untyped-def]
    existing = tmp_path / ".kiro" / "steering"
    existing.mkdir(parents=True)
    agent_file = tmp_path / ".kiro" / "agents" / f"{EDIT_AGENT_NAME}.md"
    captured: dict[str, str] = {}

    def fake_popen(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured["text"] = agent_file.read_text(encoding="utf-8")
        return _fake_proc()

    with patch("subprocess.Popen", side_effect=fake_popen):
        run_kiro_in_workdir("edit", cwd=str(tmp_path))

    text = captured["text"]
    assert 'tools: ["read", "write"]' in text
    assert "capability: shell\n      effect: deny" in text
    assert not agent_file.exists()
    assert existing.is_dir()  # 既存の .kiro は消さない


def test_agent_removed_even_on_failure(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc(1, "", "boom")):
        with pytest.raises(KiroExitError):
            run_kiro_text("p", cwd=str(tmp_path))
    assert not (tmp_path / ".kiro").exists()


def test_existing_agent_file_is_not_overwritten(tmp_path) -> None:  # type: ignore[no-untyped-def]
    agent_file = tmp_path / ".kiro" / "agents" / f"{TEXT_AGENT_NAME}.md"
    agent_file.parent.mkdir(parents=True)
    agent_file.write_text("user content", encoding="utf-8")
    with patch("subprocess.Popen") as popen:
        with pytest.raises(KiroError):
            run_kiro_text("p", cwd=str(tmp_path))
    popen.assert_not_called()
    assert agent_file.read_text(encoding="utf-8") == "user content"


def test_policy_is_authorized_before_launch(_allow_policy_and_exe: MagicMock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    _allow_policy_and_exe.side_effect = AgyPolicyDeniedError("AGY_POLICY_DENIED: x")
    with patch("subprocess.Popen") as popen:
        with pytest.raises(AgyPolicyDeniedError):
            run_kiro_text("p", cwd=str(tmp_path), project_key="k")
    popen.assert_not_called()
    assert _allow_policy_and_exe.call_args.kwargs["operation"] == "text"


def test_nonzero_exit_is_classified(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc(1, "", "Rate limit exceeded")):
        with pytest.raises(KiroQuotaError):
            run_kiro_text("p", cwd=str(tmp_path))
    with patch("subprocess.Popen", return_value=_fake_proc(1, "", "not logged in")):
        with pytest.raises(KiroAuthError):
            run_kiro_text("p", cwd=str(tmp_path))
    with patch("subprocess.Popen", return_value=_fake_proc(3, "", "boom")):
        with pytest.raises(KiroExitError) as ei:
            run_kiro_text("p", cwd=str(tmp_path))
    assert ei.value.returncode == 3


def test_timeout_message_contains_timed_out(tmp_path) -> None:  # type: ignore[no-untyped-def]
    proc = _fake_proc()
    proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="kiro", timeout=1)
    with patch("subprocess.Popen", return_value=proc):
        with patch("tools.backends.kiro_client._terminate_process_tree") as term:
            with pytest.raises(KiroTimeoutError, match="timed out"):
                run_kiro_text("p", cwd=str(tmp_path), timeout=1)
    term.assert_called_once()


# ---------------------------------------------------------------------------
# run_kiro_edit
# ---------------------------------------------------------------------------


def test_run_kiro_edit_cleans_up_and_wraps_errors() -> None:
    with (
        patch("tools.backends.kiro_runner.prepare_guard"),
        patch("tools.backends.kiro_runner.cleanup_unauthorized_aider_artifacts") as cleanup,
        patch(
            "tools.backends.kiro_runner.run_kiro_in_workdir",
            side_effect=KiroTimeoutError("kiro execution timed out after 1 seconds"),
        ),
    ):
        cleanup.return_value = []
        with pytest.raises(KiroRunError, match="timed out"):
            run_kiro_edit("i", ["a.py"], "/work")
    cleanup.assert_called_once()


def test_run_kiro_edit_policy_denied_skips_cleanup() -> None:
    with (
        patch("tools.backends.kiro_runner.prepare_guard"),
        patch("tools.backends.kiro_runner.cleanup_unauthorized_aider_artifacts") as cleanup,
        patch(
            "tools.backends.kiro_runner.run_kiro_in_workdir",
            side_effect=AgyPolicyDeniedError("AGY_POLICY_DENIED: x"),
        ),
    ):
        with pytest.raises(KiroRunError, match="AGY_POLICY_DENIED"):
            run_kiro_edit("i", ["a.py"], "/work")
    cleanup.assert_not_called()


def test_run_kiro_edit_success() -> None:
    with (
        patch("tools.backends.kiro_runner.prepare_guard"),
        patch("tools.backends.kiro_runner.cleanup_unauthorized_aider_artifacts", return_value=[]),
        patch("tools.backends.kiro_runner.run_kiro_in_workdir", return_value="ok") as run,
    ):
        assert run_kiro_edit("i", ["a.py"], "/work", timeout=5, project_key="p") is True
    assert run.call_args.kwargs == {
        "cwd": "/work",
        "timeout": 5,
        "project_key": "p",
        "model": None,
    }


def test_run_kiro_edit_passes_model() -> None:
    with (
        patch("tools.backends.kiro_runner.prepare_guard"),
        patch("tools.backends.kiro_runner.cleanup_unauthorized_aider_artifacts", return_value=[]),
        patch("tools.backends.kiro_runner.run_kiro_in_workdir", return_value="ok") as run,
    ):
        run_kiro_edit("i", ["a.py"], "/work", model="claude-haiku-5.5")
    assert run.call_args.kwargs["model"] == "claude-haiku-5.5"


# ---------------------------------------------------------------------------
# モデル指定 (--model)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [None, "", "  ", "kiro-default"])
def test_resolve_model_args_omits_flag_for_default(model: str | None) -> None:
    assert resolve_kiro_model_args(model) == []


def test_resolve_model_args_passes_haiku() -> None:
    assert resolve_kiro_model_args("claude-haiku-5.5") == ["--model", "claude-haiku-5.5"]


@pytest.mark.parametrize("model", ["--trust-all-tools", "-a", "a b", "x;rm", "モデル"])
def test_resolve_model_args_rejects_unsafe_values(model: str) -> None:
    with pytest.raises(ValueError):
        resolve_kiro_model_args(model)


def test_text_and_edit_pass_model_to_command(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc()) as popen:
        run_kiro_text("p", cwd=str(tmp_path), model="claude-haiku-5.5")
    cmd = popen.call_args.args[0]
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5.5"

    with patch("subprocess.Popen", return_value=_fake_proc()) as popen:
        run_kiro_in_workdir("p", cwd=str(tmp_path), model="claude-haiku-5.5")
    cmd = popen.call_args.args[0]
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5.5"


def test_model_omitted_when_default(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with patch("subprocess.Popen", return_value=_fake_proc()) as popen:
        run_kiro_text("p", cwd=str(tmp_path), model="kiro-default")
    assert "--model" not in popen.call_args.args[0]


def test_models_yaml_kiro_profile_uses_haiku() -> None:
    from tools.workspace.config_loader import get_backend_execution_config

    cfg = get_backend_execution_config()
    assert cfg.profiles["kiro_default"].backend == "kiro"
    assert cfg.profiles["kiro_default"].model == "claude-haiku-5.5"
    # routes は agy のまま (自動切替しない)
    assert set(cfg.routes.values()) == {"agy_default"}


# ---------------------------------------------------------------------------
# 統合ポイント (config / coordinator / llm_client / error category)
# ---------------------------------------------------------------------------


def test_profile_accepts_kiro_and_rejects_endpoint_fields() -> None:
    from pydantic import ValidationError

    from tools.workspace.config_loader import ProfileConfig

    assert ProfileConfig(backend="kiro", model="kiro-default").backend == "kiro"
    with pytest.raises(ValidationError, match="backend is kiro"):
        ProfileConfig(backend="kiro", model="m", openai_endpoint="http://localhost:1")


def test_kiro_adapter_calls_action_with_profile() -> None:
    from tools.backends.backend_coordinator import KiroBackendAdapter
    from tools.workspace.config_loader import ProfileConfig

    profile = ProfileConfig(backend="kiro", model="kiro-default")
    assert KiroBackendAdapter(profile).execute({"action": lambda p: p.backend}) == "kiro"
    with pytest.raises(ValueError):
        KiroBackendAdapter(profile).execute({})


def test_call_llm_kiro_uses_text_runner() -> None:
    from tools.backends import llm_client
    from tools.workspace.config_loader import ProfileConfig

    profile = ProfileConfig(backend="kiro", model="kiro-default", timeout=33)
    captured: dict = {}

    def fake_text(
        prompt: str, *, timeout: int, cwd: str, project_key: str | None, model: str | None
    ) -> str:
        captured.update(prompt=prompt, timeout=timeout, cwd=cwd, model=model)
        return '{"verdict": "LGTM"}'

    class FakeCoordinator:
        def execute(self, intent: str, request: dict):  # type: ignore[no-untyped-def]
            return request["action"](profile)

    with (
        patch.object(llm_client, "get_coordinator", return_value=FakeCoordinator()),
        patch.object(llm_client, "run_kiro_text", side_effect=fake_text),
    ):
        result = llm_client.call_llm("reviewer", "sys", "usr", expect_json=True)

    assert result == {"verdict": "LGTM"}
    assert captured["timeout"] == 33
    assert captured["model"] == "kiro-default"
    assert "[SYSTEM]" in captured["prompt"] and "Output ONLY a single JSON" in captured["prompt"]


def test_classify_error_category_for_kiro() -> None:
    from tools.core.orchestrator_graph import classify_error_category

    assert classify_error_category(KiroAuthError("x", returncode=1)) == "KIRO_AUTH"
    assert classify_error_category(KiroQuotaError("x", returncode=1)) == "KIRO_QUOTA"
    # KiroRunError で型が失われても、メッセージから判定できる
    auth = KiroRunError("kiro process failed with returncode 1: not logged in")
    quota = KiroRunError("kiro process failed with returncode 1: rate limit")
    assert classify_error_category(auth) == "KIRO_AUTH"
    assert classify_error_category(quota) == "KIRO_QUOTA"
    assert classify_error_category(KiroRunError("kiro execution timed out after 1 seconds")) == (
        "LLM_TIMEOUT"
    )
    # 既存の agy 判定は変わらない
    assert classify_error_category(RuntimeError("status 401")) == "AGY_AUTH"


_PREFIX = "kiro process failed with returncode 1: "


@pytest.mark.parametrize(
    ("message", "expected_category"),
    [
        # 認証失効 (公式ドキュメントの記述に基づく文言。実機の文言は未取得)
        (_PREFIX + "Error: not signed in. Run kiro-cli login", "KIRO_AUTH"),
        (_PREFIX + "Please sign in again to continue", "KIRO_AUTH"),
        (
            _PREFIX
            + "AccessDeniedException: The security token included in the request is expired",
            "KIRO_AUTH",
        ),
        (_PREFIX + '{"errorType":"ExpiredTokenException"}', "KIRO_AUTH"),
        # クォータ・スロットリング
        (
            _PREFIX + '{"errorType":"ThrottlingException","retryErrorType":"THROTTLING"}',
            "KIRO_QUOTA",
        ),
        (_PREFIX + "You have reached your monthly credit limit", "KIRO_QUOTA"),
        (_PREFIX + "Usage limit exceeded for this billing period", "KIRO_QUOTA"),
        # 実機で取得した実データ: 存在しないモデル。認証でもクォータでもない
        (
            _PREFIX
            + "Error: The model 'x' is not available. (code -32000): "
            + '{"errorType":"InvalidModelError","retryErrorType":"CLIENT_ERROR"}',
            "SYSTEM_ERROR",
        ),
    ],
)
def test_classify_error_category_kiro_messages(message: str, expected_category: str) -> None:
    from tools.core.orchestrator_graph import classify_error_category

    assert classify_error_category(KiroRunError(message)) == expected_category
