"""kiro-cli (Kiro CLI) をサブプロセスとして起動する共通の薄いクライアントモジュール.

ADR 0005 に従い、agy_client と構造をそろえつつコードは共有しない (YAGNI)。
実行ファイルの解決・起動・タイムアウト処理・終了コード判定のみを担う。
プロンプトの組み立てや一時ディレクトリの管理は呼び出し側の責務とする。

- プロンプトは位置引数ではなく標準入力で渡す (コマンドライン長制限・プロセス一覧への露出を避ける)。
- `--trust-all-tools` は使わない (最小権限)。
- 認証情報 (Kiro CLI のログイン情報 / KIRO_API_KEY) は読まず、記録しない。
"""

import contextlib
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

from tools.backends.agy_policy import authorize_agy_execution

logger = logging.getLogger("kiro_client")

# テキスト応答器: ツールを一切信頼しない。
TEXT_TRUST_TOOLS_ARG = "--trust-tools="
# コード編集: 読み書き用ツールだけを信頼する。シェル実行は信頼しない。
EDIT_TRUST_TOOLS_ARG = "--trust-tools=fs_read,fs_write"

# --trust-tools は「確認なしで実行する範囲」を指定するだけで、ユーザーのグローバル
# permissions.yaml が許可しているツールを拒否できない (実機確認済み、ADR 0005)。
# 権限は専用 agent の `tools` (見えるツール) と `permissions` の deny で制限する。
# --agent は名前解決のみ (パス指定不可) のため、起動前に cwd の .kiro/agents/ へ定義を生成し、
# 終了後に削除する。agent が見つからなければ kiro-cli は終了コード 4 で失敗する (制限なしでは動かない)。
TEXT_AGENT_NAME = "sbos-text"
EDIT_AGENT_NAME = "sbos-edit"

_TEXT_AGENT_DEFINITION = """---
name: sbos-text
description: SBOS text-only responder (no tools)
tools: []
includeMcpJson: false
includePowers: false
permissions:
  rules:
    - capability: all
      effect: deny
---

You are a text-only responder. Answer the request directly in text.
"""

_EDIT_AGENT_DEFINITION = """---
name: sbos-edit
description: SBOS code editor (read/write files only, no shell)
tools: ["read", "write"]
includeMcpJson: false
includePowers: false
permissions:
  rules:
    - capability: shell
      effect: deny
    - capability: web_fetch
      effect: deny
    - capability: web_search
      effect: deny
    - capability: subagent
      effect: deny
---

You are a code editing agent. Edit files directly in the working tree.
"""

_AGENT_DEFINITIONS = {
    TEXT_AGENT_NAME: _TEXT_AGENT_DEFINITION,
    EDIT_AGENT_NAME: _EDIT_AGENT_DEFINITION,
}


@contextlib.contextmanager
def _installed_agent(cwd: str, agent_name: str) -> Iterator[None]:
    """cwd の .kiro/agents/ に agent 定義を一時生成し、終了時に自分が作ったものだけ削除する."""
    base = Path(cwd)
    agents_dir = base / ".kiro" / "agents"
    agent_file = agents_dir / f"{agent_name}.md"
    created_dirs: list[Path] = []
    for d in (base / ".kiro", agents_dir):
        if not d.exists():
            created_dirs.append(d)
    if agent_file.exists():
        raise KiroError(f"agent 定義が既に存在するため上書きしません: {agent_file.name}")
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent_file.write_text(_AGENT_DEFINITIONS[agent_name], encoding="utf-8", newline="\n")
    try:
        yield
    finally:
        try:
            agent_file.unlink()
        except FileNotFoundError:
            pass
        for d in reversed(created_dirs):
            try:
                d.rmdir()  # 空のときだけ削除される
            except OSError:
                pass


class KiroError(Exception):
    """kiro-cli 実行時の基底例外."""

    pass


class KiroNotFoundError(KiroError):
    """kiro-cli の実行ファイルが見つからない場合の例外."""

    pass


class KiroTimeoutError(KiroError):
    """kiro-cli の実行がタイムアウトした場合の例外.

    メッセージには必ず部分文字列 'timed out' を含める
    (呼び出し側の LLM_TIMEOUT 判定が部分文字列一致のため)。
    """

    pass


class KiroExitError(KiroError):
    """kiro-cli が非0の終了コードで終了した場合の例外."""

    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode


class KiroAuthError(KiroExitError):
    """kiro-cli の認証エラー (未ログイン、トークン失効、401/403等)."""

    pass


class KiroQuotaError(KiroExitError):
    """kiro-cli のクォータ超過・レート制限エラー (429等)."""

    pass


_AUTH_KEYWORDS = (
    "unauthorized",
    "authentication",
    "not logged in",
    "not signed in",
    "please log in",
    "please sign in",
    "sign in again",
    "login required",
    "kiro-cli login",
    "auth error",
    "invalid api key",
    "token expired",
    "token included in the request is expired",
    "accessdenied",
    "expiredtoken",
    "status 401",
    "status 403",
    "http 401",
    "http 403",
    "error 401",
    "error 403",
)

_QUOTA_KEYWORDS = (
    "quota",
    "rate limit",
    "too many requests",
    "throttl",
    "usage limit",
    "limit exceeded",
    "credit limit",
    "credits exhausted",
    "status 429",
    "http 429",
    "error 429",
)


def classify_kiro_exit(message: str, returncode: int) -> KiroExitError:
    """stderr / メッセージ / 終了コードから KiroExitError のサブクラスを判定・生成する.

    判定キーワードは公式仕様と一般的な文言に基づく暫定値で、
    実測値 (無効な認証での失敗時メッセージ) が得られ次第確定する (ADR 0005 未確認事項)。
    """
    lower_msg = message.lower()
    if any(kw in lower_msg for kw in _AUTH_KEYWORDS):
        return KiroAuthError(message, returncode=returncode)
    if any(kw in lower_msg for kw in _QUOTA_KEYWORDS):
        return KiroQuotaError(message, returncode=returncode)
    return KiroExitError(message, returncode=returncode)


_MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# profile.model にこの値(または空)を指定すると --model を渡さず、kiro-cli 側の既定モデルを使う。
KIRO_DEFAULT_MODEL_SENTINEL = "kiro-default"


def resolve_kiro_model_args(model: Optional[str]) -> list[str]:
    """profile.model から kiro-cli の `--model` 引数を決める.

    - 空、または "kiro-default" なら指定しない (kiro-cli の既定モデルを使う)。
    - それ以外はモデル ID として検証し、`["--model", <id>]` を返す。
      先頭が `-` の値などはオプション注入になり得るため、英数字始まりの ID だけを許可する。
    """
    value = (model or "").strip()
    if not value or value == KIRO_DEFAULT_MODEL_SENTINEL:
        return []
    if not _MODEL_ID_PATTERN.match(value):
        raise ValueError(f"kiro のモデルIDが不正です: {value!r}")
    return ["--model", value]


def resolve_kiro_executable() -> str:
    """kiro-cli 実行ファイルのパスを解決する.

    1. SBOS_KIRO_EXECUTABLE が設定されていれば、その値を使う。
    2. shutil.which("kiro-cli") で PATH から探す (Windows では .exe も解決される)。
    3. 見つからなければ KiroNotFoundError を送出する
       (文字列 "kiro-cli" へのフォールバックはしない。未導入を確実に検知するため)。
    """
    configured = os.environ.get("SBOS_KIRO_EXECUTABLE", "").strip()
    if configured:
        return configured

    found = shutil.which("kiro-cli")
    if found:
        return found

    raise KiroNotFoundError(
        "kiro-cli の実行ファイルが見つかりません。"
        "PATH または環境変数 SBOS_KIRO_EXECUTABLE を確認してください。"
    )


def _terminate_process_tree(proc: "subprocess.Popen[str]") -> None:
    """タイムアウトした子プロセスとその子孫プロセスをまとめて終了する."""
    pid = proc.pid
    if sys.platform.startswith("win"):
        try:
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
            )
            logger.warning(
                f"kiro プロセスツリーを終了しました (taskkill /F /T, pid={pid}, rc={result.returncode})"
            )
        except Exception as e:
            logger.warning(f"kiro プロセスツリーの終了に失敗しました (taskkill, pid={pid}): {e}")
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            logger.warning(f"kiro プロセスグループを終了しました (killpg, pid={pid})")
        except ProcessLookupError:
            pass
        except Exception as e:
            logger.warning(f"kiro プロセスグループの終了に失敗しました (killpg, pid={pid}): {e}")
    try:
        proc.kill()
    except OSError:
        pass


def _run_kiro(
    prompt: str,
    *,
    cwd: str,
    timeout: int,
    project_key: Optional[str],
    operation: Literal["text", "edit", "review"],
    trust_tools_arg: str,
    agent_name: str,
    model: Optional[str] = None,
) -> str:
    """kiro-cli を専用 agent 付きで非対話起動し、stdout(str)を返す.

    - 外部送信ポリシー (ADR 0004) は agy と同じ設定で起動前に認可する。
    - 実行ファイルが見つからなければ KiroNotFoundError をそのまま伝播する。
    - cwd の .kiro/agents/ に agent 定義を一時生成し、終了後に削除する。
    - 終了コードが非0なら KiroExitError (またはそのサブクラス) を送出する。
    - タイムアウト時は KiroTimeoutError を送出する。
    """
    if not cwd:
        raise ValueError("kiro 起動には cwd が必須です (agent 定義の一時生成先のため)")
    authorize_agy_execution(project_key=project_key, operation=operation, cwd=cwd)
    kiro_exe = resolve_kiro_executable()
    cmd = [kiro_exe, "chat", "--v3", "--no-interactive", "--agent", agent_name, trust_tools_arg]
    model_arg = resolve_kiro_model_args(model)
    cmd.extend(model_arg)

    popen_kwargs: dict[str, Any] = {}
    if not sys.platform.startswith("win"):
        popen_kwargs["start_new_session"] = True

    with _installed_agent(cwd, agent_name):
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        try:
            stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(proc)
            proc.wait()
            raise KiroTimeoutError(f"kiro execution timed out after {timeout} seconds") from None

    if proc.returncode != 0:
        output = "\n".join(part for part in (stdout, stderr) if part)
        err_msg = f"kiro process failed with returncode {proc.returncode}: {output[:500]}"
        raise classify_kiro_exit(err_msg, returncode=proc.returncode)

    return stdout or ""


def run_kiro_text(
    prompt: str,
    *,
    timeout: int = 180,
    cwd: str,
    project_key: Optional[str] = None,
    model: Optional[str] = None,
) -> str:
    """kiro-cli をテキスト応答用に起動する (ツールを一切信頼しない)."""
    return _run_kiro(
        prompt,
        cwd=cwd,
        timeout=timeout,
        project_key=project_key,
        operation="text",
        trust_tools_arg=TEXT_TRUST_TOOLS_ARG,
        agent_name=TEXT_AGENT_NAME,
        model=model,
    )


def run_kiro_in_workdir(
    prompt: str,
    *,
    cwd: str,
    timeout: int = 1200,
    project_key: Optional[str] = None,
    model: Optional[str] = None,
) -> str:
    """kiro-cli を指定ワークツリーで編集実行用に起動する.

    cwd は必須 (衛星ワークツリー)。空文字列や None の場合は ValueError を送出する。
    """
    if not cwd:
        raise ValueError("run_kiro_in_workdir requires a non-empty cwd")
    return _run_kiro(
        prompt,
        cwd=cwd,
        timeout=timeout,
        project_key=project_key,
        operation="edit",
        trust_tools_arg=EDIT_TRUST_TOOLS_ARG,
        agent_name=EDIT_AGENT_NAME,
        model=model,
    )
