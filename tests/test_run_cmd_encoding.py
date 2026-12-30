"""run_cmd が UTF-8 の出力を OS の既定文字コードに依存せず読めることを検証する.

Windows (cp932) で、ruff や git が出力した UTF-8 の日本語を run_cmd が読む際に
UnicodeDecodeError となり、stdout が None になる不具合の回帰テスト。
"""

import subprocess
import sys
from pathlib import Path

from tools.core.orchestrator_graph import run_cmd

# cp932 では不正なバイト列になる UTF-8 の日本語(「あ」= E3 81 82)を標準出力へ書き出す。
_EMIT_UTF8 = (
    "import sys; sys.stdout.buffer.write('\\u3042\\u3044\\u3046 ruff: \\u30a8\\u30e9\\u30fc'"
    ".encode('utf-8'))"
)


def test_run_cmd_decodes_utf8_stdout() -> None:
    res = run_cmd([sys.executable, "-c", _EMIT_UTF8])

    assert res.returncode == 0
    assert res.stdout == "あいう ruff: エラー"


def test_run_cmd_decodes_utf8_stderr() -> None:
    code = (
        "import sys; sys.stderr.buffer.write('\\u3042\\u3044\\u3046'.encode('utf-8')); sys.exit(1)"
    )
    res = run_cmd([sys.executable, "-c", code])

    assert res.returncode == 1
    assert res.stderr == "あいう"


def test_run_command_in_run_task_decodes_utf8() -> None:
    """run_task.run_command(衛星クリーンアップの中核)も UTF-8 を読める."""
    from tools.run_task import run_command

    res = run_command([sys.executable, "-c", _EMIT_UTF8], check=True)

    assert res.stdout == "あいう ruff: エラー"


def test_run_cmd_replaces_invalid_bytes_instead_of_dropping_output() -> None:
    """不正なバイト列があっても stdout を None にせず、置換文字で返す."""
    code = "import sys; sys.stdout.buffer.write(b'ok:' + bytes([0x82, 0xFF]) + b':end')"
    res = run_cmd([sys.executable, "-c", code])

    assert res.stdout is not None
    assert res.stdout.startswith("ok:")
    assert res.stdout.endswith(":end")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_get_git_diff_reads_japanese_content(tmp_path: Path) -> None:
    """review_node が使う git diff が、日本語を含む差分を読めて None にならない.

    cp932 では読めない UTF-8 のバイト列を含む差分で、GitDiffError('NoneType' ...) になる回帰テスト。
    """
    from tools.workspace.git_utils import get_git_diff

    _git(tmp_path, "init", "-q")
    target = tmp_path / "a.py"
    target.write_bytes("x = 1\n".encode("utf-8"))
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-qm", "init")
    target.write_bytes("x = 2  # 検索を高速化する\n".encode("utf-8"))

    diff = get_git_diff(cwd=str(tmp_path))

    assert "検索を高速化する" in diff


def test_get_current_branch_still_works(tmp_path: Path) -> None:
    from tools.workspace.git_utils import get_current_branch

    _git(tmp_path, "init", "-q", "-b", "feature-x")
    (tmp_path / "a.txt").write_bytes(b"a")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-qm", "init")

    assert get_current_branch(str(tmp_path)) == "feature-x"
