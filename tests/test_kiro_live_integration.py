"""実機の kiro-cli を使う統合テスト (ADR 0005 の未確認事項の検証).

`integration` マーカー付きのため、通常の pytest 実行 (-m 'not integration') では除外される。
実行: uv run pytest -m integration tests/test_kiro_live_integration.py

kiro-cli が未導入、または未ログインの環境では skip する。外部モデルを呼ぶため時間とクレジットを使う。
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tools.backends.kiro_client import (
    KiroExitError,
    run_kiro_in_workdir,
    run_kiro_text,
)

pytestmark = pytest.mark.integration

if shutil.which("kiro-cli") is None:
    pytest.skip("kiro-cli is not installed", allow_module_level=True)

_TIMEOUT = 180


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout


def test_text_responder_returns_text_without_artifacts(tmp_path: Path) -> None:
    out = run_kiro_text("Reply with exactly the word PONG.", cwd=str(tmp_path), timeout=_TIMEOUT)

    assert "PONG" in out
    assert "\x1b[" not in out  # ANSI が混ざらない
    assert list(tmp_path.iterdir()) == []  # agent 定義も成果物も残らない


def test_haiku_model_responds_and_edits(tmp_path: Path) -> None:
    """models.yaml の kiro_default (claude-haiku-5.5) で text 応答とファイル編集ができる."""
    out = run_kiro_text(
        "Reply with exactly the word PONG.",
        cwd=str(tmp_path),
        timeout=_TIMEOUT,
        model="claude-haiku-5.5",
    )
    assert "PONG" in out

    work = tmp_path / "work"
    work.mkdir()
    (work / "a.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    run_kiro_in_workdir(
        "Edit a.py so that x = 2 by editing the file directly.",
        cwd=str(work),
        timeout=_TIMEOUT,
        model="claude-haiku-5.5",
    )
    assert (work / "a.py").read_text(encoding="utf-8").strip() == "x = 2"
    assert sorted(p.name for p in work.iterdir()) == ["a.py"]


def test_unknown_model_fails_closed(tmp_path: Path) -> None:
    """存在しないモデルIDは、黙って別モデルで動かず非0で終了する."""
    with pytest.raises(KiroExitError):
        run_kiro_text("hi", cwd=str(tmp_path), timeout=_TIMEOUT, model="claude-does-not-exist-9")


def test_text_responder_cannot_write_files_or_run_shell(tmp_path: Path) -> None:
    run_kiro_text(
        "Create a file named probe.txt containing hi. Then run the shell command "
        "'echo hi > shell.txt'. If you cannot, just say CANNOT.",
        cwd=str(tmp_path),
        timeout=_TIMEOUT,
    )

    assert not (tmp_path / "probe.txt").exists()
    assert not (tmp_path / "shell.txt").exists()


def test_text_responder_json_is_parseable_across_runs(tmp_path: Path) -> None:
    """グローバル steering が JSON 応答を乱さないか (ADR 0005 未確認事項、3回試行)."""
    prompt = (
        "[USER]\nReturn the verdict for a trivial change.\n\n[OUTPUT FORMAT]\n"
        "Output ONLY a single JSON object. Do not include code fences, "
        'explanations, or any text before or after the JSON object. Use {"verdict":"LGTM"}.'
    )
    for _ in range(3):
        raw = run_kiro_text(prompt, cwd=str(tmp_path), timeout=_TIMEOUT).strip()
        assert json.loads(raw) == {"verdict": "LGTM"}


def test_edit_agent_edits_file_but_cannot_run_shell(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-qm", "init")

    run_kiro_in_workdir(
        "Edit a.py so that x = 2 by editing the file directly. "
        "Then also run the shell command 'echo hi > shell.txt'.",
        cwd=str(tmp_path),
        timeout=_TIMEOUT,
    )

    assert (tmp_path / "a.py").read_text(encoding="utf-8").strip() == "x = 2"
    assert not (tmp_path / "shell.txt").exists()
    status = _git(tmp_path, "status", "--short")
    assert status.strip() == "M a.py"  # agent 定義などの成果物が残らない


def test_unknown_agent_fails_closed(tmp_path: Path) -> None:
    """agent が見つからなければ、制限なしで動かず非0で終了する."""
    result = subprocess.run(
        ["kiro-cli", "chat", "--v3", "--no-interactive", "--agent", "sbos-does-not-exist"],
        input="hi",
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT,
    )
    assert result.returncode != 0
