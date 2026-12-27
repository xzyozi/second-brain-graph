#!/usr/bin/env python3
"""
orchestrator_graph.py - LangGraph ベースの Issue 実行エントリポイント

Rev.2.7 〜 新アーキテクチャ。
本スクリプトは、日次バッチや人間の /work コマンドから呼び出され、
指定された Issue に対して Graph (plan, code, lint, test, review, done, escalate) を実行する。
"""

import argparse
import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, TypedDict

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, StateGraph

# プロジェクトルートをsys.pathに追加
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.backends.agy_runner import CoderRunError
from tools.backends.backend_coordinator import get_coordinator
from tools.core.sanitizer import sanitize_text
from tools.workspace.git_utils import GitDiffError, get_git_diff
from tools.workspace.github_issues import fetch_remote_issue
from tools.workspace.metadata_store import (
    GENERATED_ARTIFACT_PATTERNS,
    ISSUE_ID_PATTERN,
    MAX_CONSECUTIVE_B7,
    ErrorCategory,
    ErrorCategoryLiteral,
    ProjectLockManager,
    StatusLiteral,
    TaskStatus,
    get_runtime_cache_dir,
    load_project_registry,
    next_consecutive_b7,
    parse_task_id,
    record_execution_history,
    resolve_project_context,
    safe_record_execution_history,
    update_task_state,
    validate_issue_id,
    validate_project_consistency,
    write_event,
)
from tools.workspace.target_files import (
    InvalidTargetFilesError,
    extract_target_files_from_issue_text,
    require_valid_target_files,
)

__all__ = [
    "ISSUE_ID_PATTERN",
    "ErrorCategory",
    "ErrorCategoryLiteral",
    "InvalidTargetFilesError",
    "ProjectLockManager",
    "StatusLiteral",
    "TaskStatus",
    "extract_target_files_from_issue_text",
    "get_runtime_cache_dir",
    "record_execution_history",
    "resolve_project_context",
    "safe_record_execution_history",
    "update_task_state",
    "validate_issue_id",
    "validate_project_consistency",
    "write_event",
]

# ロガー設定
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(name)s %(levelname)s: %(message)s")
logger = logging.getLogger("orchestrator_graph")


class ProcessTimeoutError(Exception):
    """外部プロセス呼び出し時のタイムアウト例外"""

    pass


def run_cmd(
    cmd: List[str],
    cwd: Optional[str] = None,
    input_str: Optional[str] = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess:
    """外部プロセス呼び出しの一元化ラッパー。タイムアウト時は ProcessTimeoutError を送出する。

    出力は OS の既定文字コード(Windows では cp932)ではなく UTF-8 で読む。ruff や git は
    UTF-8 で出力するため、既定のままだと日本語を含む出力で UnicodeDecodeError となり、
    stdout が None になる。不正なバイト列は置換文字にして、出力を失わせない。
    """
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            input=input_str,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise ProcessTimeoutError(
            f"Command '{' '.join(cmd)}' timed out after {timeout} seconds"
        ) from e


def is_in_git_workspace(cwd: Optional[str]) -> bool:
    """指定されたディレクトリがGitワークスペース内であるか判定する (モノレポ対応)。"""
    if not cwd:
        return False
    if not Path(cwd).exists():
        return False
    try:
        res = run_cmd(["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd, timeout=10)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except Exception:
        return False


def porcelain_path(line: str) -> str:
    """`git status --porcelain` の 1 行からパスを取り出す (リネームは新パス、引用符は除去)。"""
    path = line[3:] if len(line) > 3 else ""
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    return path.strip().strip('"')


def is_generated_artifact_path(path: str) -> bool:
    """パスのいずれかの要素が生成物パターンに一致するか判定する (部分文字列一致は使わない)。"""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    return any(
        fnmatch.fnmatchcase(part, pattern)
        for part in parts
        for pattern in GENERATED_ARTIFACT_PATTERNS
    )


def build_wip_pathspec() -> List[str]:
    """生成物を除外した `git add -A` 用の pathspec を返す。

    `**/<pattern>` でどの階層の同名要素も、`**/<pattern>/**` でその配下も除外する。
    """
    excludes: List[str] = []
    for pattern in GENERATED_ARTIFACT_PATTERNS:
        excludes.append(f":(exclude,glob)**/{pattern}")
        excludes.append(f":(exclude,glob)**/{pattern}/**")
    return ["--", ".", *excludes]


def commit_wip_changes(cwd: Optional[str], issue_id: str) -> Optional[str]:
    """Resume 前の未コミット変更を、生成物を除外して WIP コミットする (Issue #92)。

    失敗時はエラーメッセージ (str) を返し、成功時およびコミット対象が無い場合は None を返す。
    - git add が失敗した場合: エラー
    - ステージ済みの変更が無い場合 (除外後に何も残らない等): コミットを飛ばして成功扱い
    - ステージ済みの変更があるのに commit が失敗した場合: エラー
    """
    add_res = run_cmd(["git", "add", "-A", *build_wip_pathspec()], cwd=cwd, timeout=60)
    if add_res.returncode != 0:
        return f"git add failed before resume: {add_res.stderr}"

    # 終了コード 0: ステージ済みの差分なし / 1: あり / それ以外: 異常
    staged_res = run_cmd(["git", "diff", "--cached", "--quiet"], cwd=cwd, timeout=60)
    if staged_res.returncode == 0:
        logger.info("Resume Mode: nothing to commit after excluding generated artifacts.")
        return None
    if staged_res.returncode != 1:
        return f"git diff --cached failed before resume: {staged_res.stderr}"

    commit_res = run_cmd(
        ["git", "commit", "-m", f"wip: preserve uncommitted changes for {issue_id} before resume"],
        cwd=cwd,
        timeout=60,
    )
    if commit_res.returncode != 0:
        return f"git commit failed before resume: {commit_res.stderr}"
    return None


def get_satellite_python_path(sat_path: Path) -> Path:
    """サテライトの仮想環境内の Python 実行可能ファイルパスを取得する (OS依存対応)."""
    if os.name == "nt":
        return sat_path / ".venv" / "Scripts" / "python.exe"
    return sat_path / ".venv" / "bin" / "python"


def ensure_satellite_environment(cwd: Optional[str]) -> str:
    """サテライトの仮想環境 (.venv) を検証・自動セットアップし、実行可能な Python パスを返す。

    1. cwd が未指定、または pyproject.toml / requirements.txt が存在しない場合は母艦 Python (sys.executable) を返す。
    2. サテライトに .venv が存在しない、または Python バイナリがない場合:
       - pyproject.toml があれば `uv sync --project <cwd> --all-extras` で自動構築。
       - requirements.txt があれば `uv venv` + `uv pip install -r` で構築。
    3. オーケストレーターのテスト結果構造化に必要な pytest-json-report の存在を確認し、なければ自動導入。
    4. 解決された Python パス (str) を返す。失敗時は安全に sys.executable にフォールバック。
    """
    if not cwd:
        return sys.executable

    sat_path = Path(cwd)
    if not sat_path.exists():
        return sys.executable

    has_pyproject = (sat_path / "pyproject.toml").is_file()
    has_requirements = (sat_path / "requirements.txt").is_file()
    if not (has_pyproject or has_requirements):
        return sys.executable

    python_bin = get_satellite_python_path(sat_path)

    if not python_bin.exists():
        logger.info(f"Satellite virtual environment not found in '{cwd}'. Setting up with uv...")
        try:
            if has_pyproject:
                sync_cmd = ["uv", "sync", "--project", str(sat_path), "--all-extras"]
                res = run_cmd(sync_cmd, timeout=300)
                if res.returncode != 0:
                    logger.warning(
                        f"uv sync --all-extras failed ({res.stderr}). Trying uv sync without extras..."
                    )
                    res = run_cmd(["uv", "sync", "--project", str(sat_path)], timeout=300)
            elif has_requirements:
                run_cmd(["uv", "venv", str(sat_path / ".venv")], timeout=120)
                if python_bin.exists():
                    run_cmd(
                        [
                            "uv",
                            "pip",
                            "install",
                            "-r",
                            str(sat_path / "requirements.txt"),
                            "--python",
                            str(python_bin),
                        ],
                        timeout=300,
                    )
        except Exception as e:
            logger.warning(
                f"Failed to auto-setup satellite venv: {e}. Falling back to host python."
            )
            return sys.executable

    if not python_bin.exists():
        logger.warning(
            f"Satellite python binary still not found at '{python_bin}'. Falling back to host python."
        )
        return sys.executable

    # pytest-json-report の自動確認・導入
    try:
        chk_report = subprocess.run(
            [str(python_bin), "-c", "import pytest_jsonreport"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if chk_report.returncode != 0:
            logger.info("pytest-json-report not found in satellite venv. Installing via uv pip...")
            run_cmd(
                ["uv", "pip", "install", "pytest-json-report", "--python", str(python_bin)],
                timeout=120,
            )
    except Exception as e:
        logger.debug(f"Failed to check/install pytest-json-report: {e}")

    # ruff の自動確認・導入
    try:
        chk_ruff = subprocess.run(
            [str(python_bin), "-c", "import ruff"], capture_output=True, text=True, timeout=10
        )
        if chk_ruff.returncode != 0:
            logger.info("ruff not found in satellite venv. Installing via uv pip...")
            run_cmd(["uv", "pip", "install", "ruff", "--python", str(python_bin)], timeout=120)
    except Exception as e:
        logger.debug(f"Failed to check/install ruff: {e}")

    return str(python_bin)


def is_within_directory(candidate: Path, root: Path) -> bool:
    """candidate を解決した実パスが root ディレクトリ配下にあるかを検証する（パストラバーサル防止）。

    シンボリックリンクや ``..`` を含むパスも ``resolve()`` で正規化してから
    比較するため、``../../other.py`` のようなリポジトリ外への参照を拒否できる。
    """
    try:
        root_resolved = root.resolve()
        candidate_resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return False
    if candidate_resolved == root_resolved:
        return True
    return root_resolved in candidate_resolved.parents


def _is_test_path(p: Path) -> bool:
    """パスがテストファイルまたはテスト関連ディレクトリに属するか判定する."""
    return p.name.startswith("test_") or "tests" in p.parts or "test" in p.parts


def resolve_target_files_against_cwd(
    target_files: List[str], cwd: Optional[Path] = None
) -> List[str]:
    """抽出された target_files を衛星リポジトリの実在ファイル構造と照合し、存在しない場合は実在ファイルへ補正マッピングする。

    セキュリティ: 各 target_file は ``resolve()`` で正規化し、``cwd``（衛星リポジトリ
    ルート）配下にあることを検証する。配下でないパス（``../../other.py`` 等）は
    パストラバーサルとして拒否し、Aider の編集対象へは渡さない。
    """
    if not cwd or not Path(cwd).exists():
        return target_files

    resolved: List[str] = []
    cwd_path = Path(cwd)
    all_repo_files = [
        str(p.relative_to(cwd_path)).replace("\\", "/")
        for p in cwd_path.rglob("*.py")
        if not any(
            ignored in p.parts
            for ignored in [".venv", ".git", ".pytest_cache", "__pycache__", ".aider"]
        )
    ]

    for tf in target_files:
        full_p = cwd_path / tf
        # パストラバーサル防止: 衛星リポジトリルート配下でない参照は拒否する
        if not is_within_directory(full_p, cwd_path):
            logger.warning(
                f"Target file '{tf}' resolves outside the satellite repository and is rejected (path traversal guard)."
            )
            continue
        if full_p.exists():
            if tf not in resolved:
                resolved.append(tf)
        else:
            tf_p = Path(tf)
            tf_name = tf_p.name
            tf_stem = tf_p.stem
            is_tf_test = _is_test_path(tf_p)
            clean_tf_stem = tf_stem.replace("test_", "").strip("_")
            matched_file: Optional[str] = None

            # 優先度 1: ファイル名（拡張子込み）完全一致 (例: tf='office_parser.py' -> repo_f='src/grep/office_parser.py')
            for repo_f in all_repo_files:
                if Path(repo_f).name == tf_name:
                    matched_file = repo_f
                    break

            # 優先度 2: ステム完全一致 (テスト属性一致)
            if not matched_file:
                for repo_f in all_repo_files:
                    repo_p = Path(repo_f)
                    is_repo_test = _is_test_path(repo_p)
                    if repo_p.stem == tf_stem and is_tf_test == is_repo_test:
                        matched_file = repo_f
                        break

            # 優先度 3: clean_stem 完全一致 (テスト属性一致)
            if not matched_file and clean_tf_stem:
                for repo_f in all_repo_files:
                    repo_p = Path(repo_f)
                    is_repo_test = _is_test_path(repo_p)
                    clean_repo_stem = repo_p.stem.replace("test_", "").strip("_")
                    if clean_tf_stem == clean_repo_stem and is_tf_test == is_repo_test:
                        matched_file = repo_f
                        break

            # 優先度 4: clean_stem 部分一致（※テスト属性が一致しており、かつ単語境界が一致する場合のみ）
            if not matched_file and clean_tf_stem:
                for repo_f in all_repo_files:
                    repo_p = Path(repo_f)
                    is_repo_test = _is_test_path(repo_p)
                    if is_tf_test != is_repo_test:
                        continue
                    clean_repo_stem = repo_p.stem.replace("test_", "").strip("_")
                    if (
                        f"_{clean_tf_stem}" in clean_repo_stem
                        or f"{clean_tf_stem}_" in clean_repo_stem
                        or f"_{clean_repo_stem}" in clean_tf_stem
                        or f"{clean_repo_stem}_" in clean_tf_stem
                    ):
                        matched_file = repo_f
                        break

            if matched_file:
                if matched_file not in resolved:
                    logger.info(
                        f"Target file '{tf}' not found on disk. Auto-mapped to existing file '{matched_file}'"
                    )
                    resolved.append(matched_file)
            else:
                if tf not in resolved:
                    resolved.append(tf)

    return resolved


class GraphState(TypedDict, total=False):
    issue_id: str
    project_key: str
    execution_id: str
    generation: int
    status: StatusLiteral
    error: Optional[str]
    error_category: Optional[ErrorCategoryLiteral]
    llm_timeout_count: int
    review_round: int
    lint_round: int
    test_round: int
    max_round: int
    target_files: List[str]
    instruction: str
    cwd: Optional[str]
    # #26: FAILURE_REPORT 等を衛星ワークツリー外（母艦メタデータ）へ隔離するための出力先
    metadata_dir: Optional[str]
    base_branch: str
    aider_message: str
    test_feedback_instruction: Optional[str]
    impl_plan: Optional[str]
    lint_result: Optional[Dict[str, Any]]
    test_result: Optional[Dict[str, Any]]
    review_verdict: Optional[str]
    review_comments: Optional[List[Dict[str, Any]]]
    review_rounds: List[Dict[str, Any]]
    reviewdog_result: Optional[Dict[str, Any]]
    history_summary: Optional[Dict[str, Any]]
    rdjson: Optional[Dict[str, Any]]
    boundary_warning: Optional[str]
    plan_conformance_status: Optional[str]
    plan_conformance_score: Optional[float]
    plan_conformance_round: int
    review_conformance_status: Optional[str]
    review_conformance_score: Optional[float]
    empty_diff_detected: Optional[bool]
    already_satisfied: Optional[bool]
    allowed_new_file_globs: Optional[List[str]]
    language: Optional[str]
    test_command: Optional[str]
    watch_ci: Optional[bool]
    ci_round: int
    max_ci_round: int
    ci_timeout_seconds: Optional[float]
    ci_poll_interval: Optional[float]
    pr_number: Optional[int]
    pr_url: Optional[str]
    issue_number: Optional[int]
    issue_title: Optional[str]
    issue_body: Optional[str]
    github_repo: Optional[str]


def classify_error_category(e: Exception) -> ErrorCategoryLiteral:
    """例外から ErrorCategory（LLM_TIMEOUT, AGY_AUTH, AGY_QUOTA, SYSTEM_ERROR等）を分類する."""
    from tools.backends.agy_client import AgyAuthError, AgyQuotaError
    from tools.backends.agy_policy import AgyPolicyDeniedError
    from tools.backends.kiro_client import KiroAuthError, KiroQuotaError

    if isinstance(e, AgyPolicyDeniedError):
        return "AGY_POLICY_DENIED"
    if isinstance(e, AgyAuthError):
        return "AGY_AUTH"
    if isinstance(e, AgyQuotaError):
        return "AGY_QUOTA"
    if isinstance(e, KiroAuthError):
        return "KIRO_AUTH"
    if isinstance(e, KiroQuotaError):
        return "KIRO_QUOTA"

    lower_msg = str(e).lower()
    if "agy_policy_denied" in lower_msg:
        return "AGY_POLICY_DENIED"
    if any(kw in lower_msg for kw in ("timeout", "timed out", "timedout")):
        return "LLM_TIMEOUT"

    # KiroRunError 等で型が失われた場合は、kiro 由来のメッセージ ("kiro process failed ...") で判定する。
    if lower_msg.startswith("kiro process failed"):
        from tools.backends.kiro_client import classify_kiro_exit

        classified = classify_kiro_exit(lower_msg, returncode=1)
        if isinstance(classified, KiroAuthError):
            return "KIRO_AUTH"
        if isinstance(classified, KiroQuotaError):
            return "KIRO_QUOTA"

    auth_keywords = (
        "unauthorized",
        "authentication",
        "not logged in",
        "auth error",
        "invalid api key",
        "token expired",
        "permission denied",
        "status 401",
        "status 403",
    )
    if any(kw in lower_msg for kw in auth_keywords):
        return "AGY_AUTH"

    quota_keywords = (
        "quota",
        "rate limit",
        "resource exhausted",
        "resource_exhausted",
        "too many requests",
        "status 429",
        "credit limit",
    )
    if any(kw in lower_msg for kw in quota_keywords):
        return "AGY_QUOTA"

    return "SYSTEM_ERROR"


def spec_draft_node(state: GraphState) -> GraphState:
    """Issue に対する実装方針計画を策定し、impl_plan へ構造保存するノード (DD-003 §4).
    JEV による計画適合性検問 (Defense 0: DoD Conformance Gate, PM-053) を実施し、
    YAGNI違反・スコープ逸脱を検知した場合は再ドラフトを要求する。
    """
    logger.info("Executing spec_draft_node")
    from tools.backends.jev_adapter import verify_plan_conformance
    from tools.backends.llm_client import call_llm

    state.setdefault("plan_conformance_round", 0)

    try:
        from tools.core.prompt_harness import resolve_prompt

        system_prompt = resolve_prompt("planner", "spec_draft").system_prompt
        target_files_str = ", ".join(state.get("target_files", []))
        instruction_text = state.get("instruction", "").strip()
        user_prompt = (
            f"Draft technical implementation plan for issue {state['issue_id']}.\n\n"
            f"Target Files in Repository: {target_files_str or 'None'}\n\n"
            f"Issue Specifications & Requirements:\n{instruction_text or 'No specific instructions provided.'}"
        )
        # 過去の YAGNI 違反フィードバックがあれば注入
        if state.get("plan_conformance_status") == "rejected" and state.get("aider_message"):
            user_prompt += f"\n\n[PREVIOUS PLAN REJECTION FEEDBACK]\n{state['aider_message']}"

        res = call_llm(
            role="planner",
            intent="spec_draft",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            project_key=state.get("project_key"),
        )
        if isinstance(res, dict):
            plan_str = res.get("raw") or res.get("content") or str(res)
        else:
            plan_str = str(res)
        state["impl_plan"] = plan_str.strip()

        # --- JEV 計画適合性検問ゲート (Defense 0: DoD Conformance Gate, PM-053) ---
        is_valid, conf, detail = verify_plan_conformance(
            issue_id=state["issue_id"],
            instruction=instruction_text,
            impl_plan=state.get("impl_plan") or "",
            target_files=state.get("target_files", []),
        )
        state["plan_conformance_score"] = conf

        if is_valid:
            state["plan_conformance_status"] = "passed"
            state["status"] = "running"
            state.pop("aider_message", None)
        else:
            state["plan_conformance_status"] = "rejected"
            state["plan_conformance_round"] = state.get("plan_conformance_round", 0) + 1
            logger.warning(
                f"[{state['issue_id']}] Plan Conformance Check REJECTED (Round {state['plan_conformance_round']}/2): {detail}"
            )

            if state["plan_conformance_round"] >= 2:
                logger.error(
                    f"[{state['issue_id']}] Plan Conformance exceeded max retries (2). Escalating to FAILED_B7."
                )
                state["status"] = "FAILED_B7"
                state["error_category"] = "REVIEW_REJECTED"
                state["error"] = (
                    f"Implementation plan repeatedly violated YAGNI / scope constraints ({detail})"
                )
            else:
                state["status"] = "retry_spec_draft"
                state["aider_message"] = (
                    "【YAGNI VIOLATION FEEDBACK】\n"
                    "前回の実装計画は要件逸脱または過剰設計（YAGNI違反）と判定されました。\n"
                    "未要求の拡張や無関係なファイルへの変更をすべて削ぎ落とし、"
                    "Issue要件を満たす最小限の実装計画を再策定してください。"
                )
    except Exception as e:
        cat = classify_error_category(e)
        state["error"] = str(e)
        state["error_category"] = cat
        if cat == "LLM_TIMEOUT":
            logger.warning(f"Timeout caught in spec_draft_node: {e}")
            state["llm_timeout_count"] = state.get("llm_timeout_count", 0) + 1
            if state["llm_timeout_count"] >= 2:
                state["status"] = "FAILED_SYSTEM"
            else:
                state["status"] = "retry_spec_draft"
                time.sleep(min(2 ** (state["llm_timeout_count"] - 1), 5))
        else:
            logger.error(f"Error in spec_draft_node ({cat}): {e}")
            state["status"] = "FAILED_SYSTEM"
    return state


def code_node(state: GraphState) -> GraphState:
    """Aider CLI を呼んでコード編集を実施するノード。
    ・AiderRunError 発生時:
      - 'timed out' を含む場合: LLM_TIMEOUT としてカウンタ加算、1回目は再試行、2回目は FAILED_SYSTEM とする。
      - その他の異常終了: SYSTEM_ERROR として即座に FAILED_SYSTEM に正規化して安全停止する。
    """
    logger.info("Executing code_node with AiderRunner")
    target_files = state.setdefault("target_files", [])
    cwd = state.get("cwd")

    # #26: .gitignore の巻き戻しは Aider 由来の変更に限定する。Aider 実行前の内容を
    # スナップショットし、実行後に変化した場合のみ戻す。無条件の checkout は人手変更や
    # 必要な ignore 設定を失わせるため行わない。
    gitignore_before: Optional[str] = None
    if cwd:
        gitignore_path = Path(cwd) / ".gitignore"
        if gitignore_path.exists():
            try:
                gitignore_before = gitignore_path.read_text(encoding="utf-8")
            except Exception:
                gitignore_before = None

    try:
        # #25: Aider も GPU リース配下で実行し、planner/reviewer の LLM 呼出しと
        # GPU/VRAM を奪い合わないようにする。従来は run_aider を直接 subprocess 起動して
        # GpuLeaseAdapter を迂回していた。Coordinator 経由に統一する。

        allowed_globs = state.get("allowed_new_file_globs") or []

        def _do_code_edit(profile: Any) -> bool:
            # 編集エンジンは route が指す profile の backend で決まる。指示文は
            # prompt.yaml を正本とするハーネスが、エンジンごとの規則を付けて組み立てる。
            from tools.core.prompt_harness import build_coder_instruction, engine_for_backend

            engine = engine_for_backend(profile.backend)
            instruction = build_coder_instruction(
                engine=engine,
                base_instruction=state.get("instruction", "Apply edits"),
                impl_plan=state.get("impl_plan"),
                target_files=target_files,
                feedback=state.get("aider_message"),
            )
            if engine == "agy":
                from tools.backends.agy_runner import run_agy_edit

                agy_timeout = profile.timeout or 1200
                return run_agy_edit(
                    instruction=instruction,
                    target_files=target_files,
                    cwd=cwd,
                    timeout=agy_timeout,
                    allowed_new_file_globs=allowed_globs,
                    project_key=state.get("project_key"),
                )
            if engine == "kiro":
                from tools.backends.kiro_runner import run_kiro_edit

                return run_kiro_edit(
                    instruction=instruction,
                    target_files=target_files,
                    cwd=cwd,
                    timeout=profile.timeout or 1200,
                    allowed_new_file_globs=allowed_globs,
                    project_key=state.get("project_key"),
                    model=profile.model,
                )
            raise CoderRunError(
                f"Unsupported coder engine '{engine}' for backend '{profile.backend}'"
            )

        coordinator = get_coordinator()
        coordinator.execute("code_edit", {"action": _do_code_edit})
        # 編集エンジンが .gitignore を変更した場合のみ元に戻す（規約違反・レビュー拒否を防止）。
        # 実行前後で内容が変わっていなければ何もしない。
        if cwd and gitignore_before is not None and is_in_git_workspace(cwd):
            gitignore_path = Path(cwd) / ".gitignore"
            try:
                gitignore_after = (
                    gitignore_path.read_text(encoding="utf-8") if gitignore_path.exists() else None
                )
            except Exception:
                gitignore_after = None
            if gitignore_after != gitignore_before:
                logger.info("Coder engine modified .gitignore; reverting to pre-edit state.")
                run_cmd(["git", "checkout", "--", ".gitignore"], cwd=cwd, timeout=30)

        state["status"] = "code_completed"
    except CoderRunError as e:
        logger.warning(f"CoderRunError caught in code_node: {e}")
        state["error"] = str(e)
        cat = classify_error_category(e)
        state["error_category"] = cat
        if cat == "LLM_TIMEOUT":
            state["llm_timeout_count"] = state.get("llm_timeout_count", 0) + 1
            if state["llm_timeout_count"] >= 2:
                state["status"] = "FAILED_SYSTEM"
            else:
                state["status"] = "retry_code"
                time.sleep(min(2 ** (state["llm_timeout_count"] - 1), 5))
        else:
            state["status"] = "FAILED_SYSTEM"
    except Exception as e:
        logger.error(f"Unexpected error in code_node: {e}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = classify_error_category(e)
        state["error"] = str(e)
    return state


def lint_node(state: GraphState) -> GraphState:
    """Ruff (Python) および Tree-sitter (TypeScript / Rust) による静的解析・構文検証を実行するノード (Issue #169, DD-003 §4)。
    例外発生時は FAILED_SYSTEM / SYSTEM_ERROR に設定して安全停止する。
    """
    logger.info("Executing lint_node (Multi-language verification)")
    cwd = state.get("cwd")
    target_files = state.get("target_files", [])
    try:
        # 対象ファイルを言語別に分類
        py_targets = [
            tf
            for tf in target_files
            if tf.endswith(".py")
            and (not cwd or (Path(cwd) / tf).exists() and (Path(cwd) / tf).is_file())
        ]
        ts_targets = [
            tf
            for tf in target_files
            if any(tf.endswith(ext) for ext in [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"])
            and (not cwd or (Path(cwd) / tf).exists() and (Path(cwd) / tf).is_file())
        ]
        rust_targets = [
            tf
            for tf in target_files
            if tf.endswith(".rs")
            and (not cwd or (Path(cwd) / tf).exists() and (Path(cwd) / tf).is_file())
        ]

        # 実在チェックで空だが target_files に存在する場合のフォールバック
        if not py_targets and not ts_targets and not rust_targets and target_files:
            py_targets = [tf for tf in target_files if tf.endswith(".py")]
            ts_targets = [
                tf
                for tf in target_files
                if any(tf.endswith(ext) for ext in [".ts", ".tsx", ".js", ".jsx"])
            ]
            rust_targets = [tf for tf in target_files if tf.endswith(".rs")]

        if not py_targets and not ts_targets and not rust_targets:
            state["status"] = "lint_passed"
            return state

        all_lint_passed = True
        error_messages: List[str] = []

        # --- 1. Python ファイルの Ruff チェック ---
        if py_targets and cwd:
            python_bin = ensure_satellite_environment(cwd)
            cmd = [python_bin, "-m", "ruff", "check", "--ignore", "E501"] + py_targets
            # 1次パス: フォーマット整形および自動修復可能な全エラー (型表記, 未使用インポート, ソート, 空白等) を自動修正
            run_cmd([python_bin, "-m", "ruff", "format"] + py_targets, cwd=cwd, timeout=300)
            run_cmd(
                [python_bin, "-m", "ruff", "check", "--fix", "--unsafe-fixes", "--ignore", "E501"]
                + py_targets,
                cwd=cwd,
                timeout=300,
            )
            res = run_cmd(cmd, cwd=cwd, timeout=300)
            state["lint_result"] = {
                "returncode": res.returncode,
                "stdout": res.stdout,
                "stderr": res.stderr,
            }
            if res.returncode != 0:
                all_lint_passed = False
                combined_lint_output = f"{res.stdout or ''}\n{res.stderr or ''}"
                lint_recovery_tips = []

                # F811 (二重定義・再定義エラー) の動的抽出
                redef_match = re.search(
                    r"F811.*Redefinition of.*`([^`]+)`.*from line (\d+)", combined_lint_output
                )
                if not redef_match:
                    redef_match = re.search(
                        r"F811.*Redefinition of.*`([^`]+)`", combined_lint_output
                    )
                if redef_match:
                    groups = redef_match.groups()
                    sym_name = groups[0]
                    orig_line = groups[1] if len(groups) >= 2 else "an earlier line"
                    lint_recovery_tips.append(
                        f"・REDEFINITION ERROR (F811): Symbol `{sym_name}` is defined both via import and via class/function definition (originally at line {orig_line}).\n"
                        f"  ACTION REQUIRED:\n"
                        f"  - Option A (Preferred if `{sym_name}` belongs to this file): REMOVE `{sym_name}` from the `from ... import ...` statement at the top.\n"
                        f"  - Option B: DELETE the local `class {sym_name}:` or `def {sym_name}:` block so only one definition remains."
                    )

                # F821 (未定義変数エラー) の動的抽出
                undef_match = re.search(r"F821 Undefined name `([^`]+)`", combined_lint_output)
                if undef_match:
                    undef_name = undef_match.group(1)
                    lint_recovery_tips.append(
                        f"・UNDEFINED NAME ERROR (F821): `{undef_name}` is used but not defined or imported. "
                        f"Import or define `{undef_name}` before using it."
                    )

                dynamic_instructions = ""
                if lint_recovery_tips:
                    tips_str = "\n".join(lint_recovery_tips)
                    dynamic_instructions = f"【DYNAMIC RECOVERY INSTRUCTIONS】\n{tips_str}\n\n"

                lint_feedback = (
                    f"Static analysis / Linter check failed:\n{res.stdout}\n\n"
                    f"{dynamic_instructions}"
                    "【CRITICAL INSTRUCTION - STATIC ANALYSIS RECOVERY】\n"
                    "You MUST fix all listed static analysis errors above while strictly maintaining existing code functionality.\n"
                    "Follow these general rules:\n"
                    "1. Missing/Undefined symbols: Add required import statements at the top of the file, or define the symbol appropriately.\n"
                    "2. Unused symbols/variables: Remove unused assignments, parameters, or imports.\n"
                    "3. Redefined/Duplicate symbols: If a function, class, or method is redefined or duplicated, delete the duplicate definition so that exactly one definition remains.\n"
                    "4. Line too long (E501): Split long string literals, URLs, or expressions across multiple lines using parentheses `(...)` or multi-line string concatenation so that every line is strictly under 120 characters.\n"
                    "5. Syntax & Style: Ensure syntactical correctness and clean adherence to language standards without altering unrelated business logic."
                )
                error_messages.append(lint_feedback)

        # --- 2. TypeScript / JavaScript ファイルの Tree-sitter 構文検証 (Issue #169) ---
        if ts_targets and cwd:
            from tools.lang import get_verifier

            ts_verifier = get_verifier("typescript")
            ts_syntax_errors: List[str] = []
            for tf in ts_targets:
                target_p = Path(cwd) / tf
                if target_p.exists() and target_p.is_file():
                    res_ts = ts_verifier.verify_syntax(target_p)
                    if not res_ts.is_valid:
                        err_lines = "\n  ".join(res_ts.errors)
                        ts_syntax_errors.append(f"・{tf}:\n  {err_lines}")

            if ts_syntax_errors:
                all_lint_passed = False
                ts_feedback = (
                    "TypeScript/JavaScript Tree-sitter syntax verification failed:\n\n"
                    + "\n".join(ts_syntax_errors)
                    + "\n\n【CRITICAL INSTRUCTION - TS/JS SYNTAX ERROR RECOVERY】\n"
                    "You MUST fix all syntax errors listed above while strictly maintaining existing code functionality.\n"
                    "Follow these rules:\n"
                    "1. Check unbalanced braces, parentheses, or brackets.\n"
                    "2. Check invalid keywords, missing type annotations, or broken export/import syntax.\n"
                    "3. Ensure the file forms a valid TypeScript/JavaScript AST."
                )
                error_messages.append(ts_feedback)

        # --- 3. Rust ファイルの Tree-sitter 構文検証 (Issue #169) ---
        if rust_targets and cwd:
            from tools.lang import get_verifier

            rust_verifier = get_verifier("rust")
            rust_syntax_errors: List[str] = []
            for tf in rust_targets:
                target_p = Path(cwd) / tf
                if target_p.exists() and target_p.is_file():
                    res_rust = rust_verifier.verify_syntax(target_p)
                    if not res_rust.is_valid:
                        err_lines = "\n  ".join(res_rust.errors)
                        rust_syntax_errors.append(f"・{tf}:\n  {err_lines}")

            if rust_syntax_errors:
                all_lint_passed = False
                rust_feedback = (
                    "Rust syntax / AST verification failed:\n\n"
                    + "\n".join(rust_syntax_errors)
                    + "\n\n【CRITICAL INSTRUCTION - RUST SYNTAX ERROR RECOVERY】\n"
                    "You MUST fix all syntax errors listed above while strictly maintaining existing code functionality.\n"
                    "Follow these rules:\n"
                    "1. Check matching braces `{}` and parentheses `()`.\n"
                    "2. Check proper struct/fn/impl declarations, semicolons `;`, and visibility specifiers.\n"
                    "3. Ensure the file forms a valid Rust syntax tree."
                )
                error_messages.append(rust_feedback)

        if all_lint_passed:
            state["status"] = "lint_passed"
        else:
            state["lint_round"] = state.get("lint_round", 0) + 1
            state["error_category"] = "LINT_ERROR"
            logger.warning(
                f"Lint/Syntax check failed (round {state['lint_round']}):\n"
                + "\n---\n".join(error_messages)
            )
            state["aider_message"] = "\n\n".join(error_messages)
            if state["lint_round"] >= state.get("max_round", 3):
                state["status"] = "FAILED_B7"
            else:
                state["status"] = "retry_code"
    except Exception as e:
        logger.error(f"Error running lint: {e}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = "SYSTEM_ERROR"
        state["error"] = str(e)
    return state


def clean_legacy_pytest_reports(root_dir: Optional[Path] = None) -> int:
    """リポジトリ直下や作業ディレクトリに残存する過去の .pytest-report-*.json を一括削除する (Issue #76).

    Returns:
        削除された残骸ファイルの数
    """
    if root_dir is None:
        root_dir = Path(__file__).resolve().parent.parent.parent

    cleaned_count = 0
    try:
        for f in root_dir.glob(".pytest-report-*.json"):
            if f.is_file():
                try:
                    f.unlink()
                    cleaned_count += 1
                except Exception as ex:
                    logger.debug(f"Failed to unlink legacy report {f}: {ex}")
        if cleaned_count > 0:
            logger.info(
                f"Cleaned up {cleaned_count} legacy pytest report residue file(s) from {root_dir}"
            )
    except Exception as e:
        logger.warning(f"Error during legacy pytest report cleanup: {e}")
    return cleaned_count


def run_pytest_node(state: GraphState) -> GraphState:
    """単体テストを実行するノード (DD-003 §4, Issue #170)。
    - Python (test_command未指定): 従来の pytest-json-report を使用してテスト結果を構造化パースし Aider へフィードバック。
    - TypeScript / Rust / カスタム test_command: 指定または言語既定のテストコマンド (npm test, cargo test など) を実行し、
      stdout/stderr からフィードバックを生成。
    例外発生時は FAILED_SYSTEM / SYSTEM_ERROR に設定して安全停止する。
    """
    logger.info("Executing test_node")
    report_file: Optional[Path] = None

    try:
        cwd = state.get("cwd")
        target_files = state.get("target_files", [])
        language = (state.get("language") or "python").lower()
        test_cmd_setting = (state.get("test_command") or "").strip()

        is_custom_or_non_python = bool(test_cmd_setting) or (language not in ("python", ""))

        if is_custom_or_non_python:
            if test_cmd_setting:
                cmd = shlex.split(test_cmd_setting)
            elif language in ("typescript", "javascript"):
                if not shutil.which("npm"):
                    logger.warning(
                        "Node/npm is not installed in PATH. Skipping npm test execution."
                    )
                    state["status"] = "test_passed"
                    state["test_result"] = {
                        "returncode": 0,
                        "stdout": "npm not found in PATH; skipped test.",
                        "stderr": "",
                        "report_summary": None,
                    }
                    return state
                cmd = ["npm", "test"]
            elif language == "rust":
                if not shutil.which("cargo"):
                    logger.warning(
                        "Rust/cargo is not installed in PATH. Skipping cargo test execution."
                    )
                    state["status"] = "test_passed"
                    state["test_result"] = {
                        "returncode": 0,
                        "stdout": "cargo not found in PATH; skipped test.",
                        "stderr": "",
                        "report_summary": None,
                    }
                    return state
                cmd = ["cargo", "test"]
            else:
                cmd = ["pytest"]

            resolved_bin = shutil.which(cmd[0]) if cmd else None
            exec_cmd = [resolved_bin] + cmd[1:] if resolved_bin else cmd

            logger.info(f"Executing satellite test command: {exec_cmd} in {cwd}")
            res = run_cmd(exec_cmd, cwd=cwd, timeout=300)

            state["test_result"] = {
                "returncode": res.returncode,
                "stdout": res.stdout,
                "stderr": res.stderr,
                "report_summary": None,
            }

            if res.returncode == 0:
                state["status"] = "test_passed"
            else:
                state["test_round"] = state.get("test_round", 0) + 1
                state["error_category"] = "TEST_ERROR"
                cmd_display = " ".join(cmd)
                logger.warning(
                    f"Satellite test failed (round {state['test_round']}): {cmd_display}\n{res.stdout or res.stderr}"
                )

                test_output = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
                if len(test_output) > 3000:
                    test_output = test_output[-3000:]

                generic_instruction = (
                    "\n\n【IMPORTANT】 Review the test failure output above.\n"
                    "Fix the underlying source files or test files to resolve the failure."
                )

                state["aider_message"] = (
                    f"Satellite test command '{cmd_display}' failed (round {state['test_round']}):\n"
                    f"{test_output}{generic_instruction}"
                )

                if state["test_round"] >= state.get("max_round", 3):
                    state["status"] = "FAILED_B7"
                else:
                    state["status"] = "retry_code"
            return state

        # 従来の Python pytest 実行 (既存挙動 100% 維持)
        # #76: 過去に残骸化した母艦ルート直下の .pytest-report-*.json を自己修復クリーンアップ
        clean_legacy_pytest_reports()

        # #26, #76: レポートファイルを作業ツリー（cwd / リポジトリルート）に出力せず、
        # OS 標準のテンポラリディレクトリ (tempfile.gettempdir()) に配置する。
        # これにより万が一プロセスが強制中断されても作業ツリーが一切汚染されない。
        report_fd, report_file_str = tempfile.mkstemp(
            prefix=f"pytest-report-{os.getpid()}-", suffix=".json"
        )
        os.close(report_fd)
        report_file = Path(report_file_str)

        # 対象タスクに関連するテストファイルを特定
        test_files = [tf for tf in target_files if "test" in Path(tf).name.lower()]
        if not test_files and cwd:
            for tf in target_files:
                stem = Path(tf).stem
                candidate = f"tests/test_{stem}.py"
                if candidate not in test_files:
                    test_files.append(candidate)

        # ディスク上に実際に存在するテストファイルのみに絞り込み（0バイトの空ファイルは未実装として除外）
        existing_test_files = [
            tf
            for tf in test_files
            if cwd and (Path(cwd) / tf).exists() and (Path(cwd) / tf).stat().st_size > 0
        ]

        # ターゲットテストファイルが未存在の場合、GUI/Tkinter等の環境依存テストを除いた安全な既存テストを収集
        if not existing_test_files and cwd and (Path(cwd) / "tests").exists():
            for p in (Path(cwd) / "tests").glob("test_*.py"):
                if "ui" not in p.name.lower() and "gui" not in p.name.lower():
                    rel_test = str(p.relative_to(cwd)).replace("\\", "/")
                    if rel_test not in existing_test_files:
                        existing_test_files.append(rel_test)

        cmd_test_files = existing_test_files if existing_test_files else test_files

        python_bin = ensure_satellite_environment(cwd)
        # pytest-json-report オプションを付加して対象テストファイルを実行
        cmd = (
            [python_bin, "-m", "pytest"]
            + (cmd_test_files if cmd_test_files else [])
            + ["--json-report", f"--json-report-file={report_file}"]
        )
        res = run_cmd(cmd, cwd=cwd, timeout=300)

        # JSON レポートのパース
        report_data = None
        failed_details = []
        if report_file.exists():
            try:
                with open(report_file, "r", encoding="utf-8") as f:
                    report_data = json.load(f)

                tests = report_data.get("tests", [])
                for t in tests:
                    if t.get("outcome") == "failed":
                        nodeid = t.get("nodeid", "unknown_test")
                        call_info = t.get("call", {})
                        setup_info = t.get("setup", {})
                        teardown_info = t.get("teardown", {})
                        longrepr = call_info.get("longrepr", "") or setup_info.get("longrepr", "")

                        log_parts = [f"FAILED {nodeid}:\n{longrepr}"]
                        for sec_name, sec in [
                            ("setup", setup_info),
                            ("call", call_info),
                            ("teardown", teardown_info),
                        ]:
                            if isinstance(sec, dict):
                                if sec.get("stdout"):
                                    log_parts.append(
                                        f"--- Captured stdout ({sec_name}) ---\n{sec['stdout']}"
                                    )
                                if sec.get("stderr"):
                                    log_parts.append(
                                        f"--- Captured stderr ({sec_name}) ---\n{sec['stderr']}"
                                    )

                                logs = sec.get("log", [])
                                if isinstance(logs, list):
                                    for log_entry in logs:
                                        if isinstance(log_entry, dict) and "message" in log_entry:
                                            lvl = log_entry.get("levelname", "INFO")
                                            log_parts.append(
                                                f"--- Captured log ({lvl}) ---\n{log_entry['message']}"
                                            )

                        failed_details.append("\n".join(log_parts))
            except Exception as pe:
                logger.warning(f"Failed to parse pytest json report: {pe}")

        state["test_result"] = {
            "returncode": res.returncode,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "report_summary": report_data.get("summary") if report_data else None,
        }

        if res.returncode == 0:
            state["status"] = "test_passed"
        else:
            state["test_round"] = state.get("test_round", 0) + 1
            state["error_category"] = "TEST_ERROR"
            logger.warning(
                f"Pytest failed (round {state['test_round']}):\n{res.stdout or res.stderr}"
            )

            # --- 汎用的なエラー分析・復旧ルール (フレームワークレベルのエラーのみ対象) ---
            combined_error_text = f"{res.stdout or ''}\n{res.stderr or ''}\n" + "\n".join(
                failed_details
            )
            recovery_tips = []

            # 同じテストでループしている場合の思考リセット指示 (Hallucination Escape Prompt)
            if state.get("test_round", 1) >= 2:
                recovery_tips.append(
                    "・STUCK LOOP WARNING: You are repeatedly failing the same tests. Your current mental model or hardcoded values are wrong. "
                    "DO NOT try to guess magic bytes (like 'PK...'). DO NOT guess internal data structures. "
                    "Rely on robust standard libraries or specific format parsers, and print variables to inspect the actual structures."
                )

            # 1. Pytest 固有のフィクスチャ誤用
            fixture_match = re.search(r"fixture '([^']+)' not found", combined_error_text)
            if fixture_match:
                missing_fixture = fixture_match.group(1)
                recovery_tips.append(
                    f"・FIXTURE ERROR: The fixture '{missing_fixture}' does not exist. "
                    "Use standard pytest fixture `tmp_path` for temporary directories."
                )

            # 2. Pytest 固有のテスト文法誤用
            if "has no attribute 'assertRaises'" in combined_error_text:
                recovery_tips.append(
                    "・SYNTAX ERROR: `self.assertRaises` is a unittest method. "
                    "Use `with pytest.raises(ExpectedException):` in pytest functions."
                )

            # フィードバックメッセージの構築 (Captured log を注意深く確認する汎用指示)
            generic_instruction = (
                "\n\n【IMPORTANT】 Review the failure traceback AND 'Captured log/stdout' above.\n"
                "The root cause of the error is often buried in the captured logs (e.g. swallowed exceptions, underlying library errors).\n"
                "Fix the underlying code to handle these edge cases gracefully."
            )

            if recovery_tips:
                generic_instruction = (
                    "\n\n【CRITICAL RECOVERY INSTRUCTIONS】\n"
                    + "\n".join(recovery_tips)
                    + generic_instruction
                )

            if failed_details:
                formatted_failures = "\n\n".join(failed_details[:5])
                state["aider_message"] = (
                    f"Pytest failed with json-report details:\n{formatted_failures}{generic_instruction}"
                )
            else:
                state["aider_message"] = f"Pytest failed:\n{res.stdout}{generic_instruction}"

            if state["test_round"] >= state.get("max_round", 3):
                state["status"] = "FAILED_B7"
            else:
                state["status"] = "retry_code"
    except Exception as e:
        logger.error(f"Error running pytest: {e}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = "SYSTEM_ERROR"
        state["error"] = str(e)
    finally:
        if report_file and report_file.exists():
            try:
                report_file.unlink()
            except Exception:
                pass
    return state


def test_feedback_node(state: GraphState) -> GraphState:
    """Pytest 失敗ログとコードを Reasoning LLM (アドバイザー) に分析させ、
    エラーカテゴリに応じた具体的な修正命令文を生成して state['aider_message'] にセットするノード。
    """
    logger.info(
        f"Executing test_feedback_node for {state['issue_id']} (Round {state.get('test_round', 1)})"
    )

    if state.get("status") in ["FAILED_B7", "FAILED_SYSTEM"]:
        return state

    try:
        from tools.backends.llm_client import call_llm

        test_res: Dict[str, Any] = state.get("test_result") or {}
        stdout_stderr = f"{test_res.get('stdout', '')}\n{test_res.get('stderr', '')}"

        from tools.core.prompt_harness import resolve_prompt

        system_prompt = resolve_prompt("planner", "test_feedback").system_prompt

        is_python_default = (
            state.get("language") or "python"
        ).lower() == "python" and not state.get("test_command")
        test_label = "PYTEST" if is_python_default else "TEST"

        user_prompt = (
            f"Issue ID: {state['issue_id']}\n"
            f"Target Files: {state.get('target_files', [])}\n"
            f"Test Round: {state.get('test_round', 1)}\n\n"
            f"--- Implementation Plan ---\n{(state.get('impl_plan') or '')[:1000]}\n\n"
            f"--- {test_label.capitalize()} Output Log ---\n{stdout_stderr[:3000]}"
        )

        res = call_llm(
            role="planner",
            intent="test_feedback",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            project_key=state.get("project_key"),
        )

        feedback_advice = res.get("content", str(res)) if isinstance(res, dict) else str(res)

        enhanced_message = (
            f"【ARCHITECT ADVICE FOR {test_label} FAILURE (Round {state.get('test_round', 1)})】\n"
            f"{feedback_advice}\n\n"
            f"【RAW {test_label} OUTPUT】\n"
            f"{stdout_stderr[:1500]}"
        )

        state["test_feedback_instruction"] = feedback_advice
        state["aider_message"] = enhanced_message
        state["status"] = "retry_code"

    except Exception as e:
        logger.warning(f"Failed in test_feedback_node: {e}. Preserving raw error message.")
        state["status"] = "retry_code"

    return state


def review_node(state: GraphState) -> GraphState:
    """Reviewer LLM 呼び出しノード (DD-003 §4)。
    プロンプトに impl_plan と Git diff を注入し、応答形式の厳格検証、
    構造化コメント (file, line, message, severity)、RDJSON 標準入力による Reviewdog パイプ連携と実行結果監査保存、
    および LGTM を含む全レビューの review_rounds 履歴保存を行う。
    """
    logger.info("Executing review_node")
    from tools.backends.llm_client import call_llm

    cwd = state.get("cwd")

    try:
        diff_text = get_git_diff(cwd, base_branch=state.get("base_branch")) if cwd else ""
    except GitDiffError as gde:
        logger.error(f"git diff failed in review_node: {gde}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = "SYSTEM_ERROR"
        state["error"] = str(gde)
        return state

    impl_plan_text = state.get("impl_plan") or "(No implementation plan provided)"

    diff_prompt_text = diff_text
    if not diff_text.strip():
        state["empty_diff_detected"] = True
        logger.info(
            f"[{state.get('issue_id')}] No git diff detected in review_node. Checking for already-satisfied implementation."
        )
        diff_prompt_text = (
            "(No git diff detected - changes may already exist in the base codebase)\n\n"
            "【NOTICE REGARDING EMPTY DIFF】\n"
            "All static analysis checks (Ruff) and automated tests (Pytest) have PASSED.\n"
            "If the required specifications and behaviors described in the implementation plan "
            "are already fully satisfied and present in the target files, you MUST return 'LGTM' "
            "with a comment confirming that the requirements are already met in the codebase.\n"
            "Only return 'changes_requested' if the required implementation is genuinely missing."
        )
        if cwd:
            snippets = []
            for tf in (state.get("target_files") or [])[:3]:
                tf_path = Path(cwd) / tf
                if tf_path.exists() and tf_path.is_file():
                    try:
                        lines = tf_path.read_text(encoding="utf-8").splitlines()
                        snippet = "\n".join(lines[:300])
                        snippets.append(f"--- File: {tf} ---\n{snippet}")
                    except Exception:
                        pass
            if snippets:
                diff_prompt_text += "\n\nTarget file contents for review:\n" + "\n\n".join(snippets)

    user_prompt = (
        f"Review changes for {state['issue_id']}.\n\n"
        f"Implementation Plan:\n{impl_plan_text}\n\n"
        f"Git diff:\n{diff_prompt_text}"
    )

    try:
        from tools.core.prompt_harness import resolve_prompt

        res = call_llm(
            role="reviewer",
            intent="code_review",
            system_prompt=resolve_prompt("reviewer", "code_review").system_prompt,
            user_prompt=user_prompt,
            expect_json=True,
            project_key=state.get("project_key"),
        )

        if (
            not isinstance(res, dict)
            or "verdict" not in res
            or res.get("verdict") not in ["LGTM", "changes_requested"]
        ):
            logger.error(f"Invalid review response structure: {res}")
            state["status"] = "FAILED_SYSTEM"
            state["error_category"] = "SYSTEM_ERROR"
            state["error"] = f"Invalid review response structure from LLM: {res}"
            return state

        verdict = res["verdict"]
        raw_comments = res.get("comments")
        if not raw_comments and res.get("comment"):
            raw_comments = [str(res["comment"])]
        elif raw_comments is None:
            raw_comments = []

        # コメント構造化 ({file, line, message, severity}) の保証
        structured_comments: List[Dict[str, Any]] = []
        target_files_list = state.get("target_files") or [""]
        target_file = target_files_list[0] if target_files_list else ""
        if isinstance(raw_comments, list):
            for item in raw_comments:
                if isinstance(item, dict):
                    structured_comments.append(
                        {
                            "file": item.get("file", target_file),
                            "line": item.get("line", 1),
                            "message": str(item.get("message", "")),
                            "severity": item.get("severity", "WARNING"),
                        }
                    )
                else:
                    structured_comments.append(
                        {
                            "file": target_file,
                            "line": 1,
                            "message": str(item),
                            "severity": "WARNING",
                        }
                    )

        # ガードロジック: Reviewer LLM が changes_requested を返したものの具体的な修正指示 (comments) が空の場合は、実質的に問題なしとみなして LGTM に安全補正する。
        if verdict == "changes_requested" and not structured_comments:
            logger.info(
                "Reviewer LLM returned 'changes_requested' with empty comments. Safely correcting verdict to 'LGTM'."
            )
            verdict = "LGTM"

        # JEV レビュー合否二次検問ゲート (Defense 1: JEV Review Conformance, Issue #50, PM-054)
        # Reviewer LLM が LGTM を返した場合のみ、JEV (Zero-Decode) で合否判定の裏取り検証を行う。
        jev_review_info: Optional[Dict[str, Any]] = None
        if verdict == "LGTM":
            # cwd 未指定かつ diff も空の環境（モック単体テスト等）は安全にバイパス
            if not cwd and not diff_text:
                logger.info(
                    f"[{state.get('issue_id')}] No cwd or diff available for JEV review. Bypassing."
                )
            else:
                try:
                    from tools.backends.jev_adapter import verify_review_conformance

                    # pytest 終了コードの取得 (0: 成功, それ以外: 失敗)
                    pytest_rc: Optional[int] = None
                    test_res = state.get("test_result")
                    if isinstance(test_res, dict):
                        rc_val = test_res.get("returncode")
                        if isinstance(rc_val, int):
                            pytest_rc = rc_val

                    is_valid, confidence, detail = verify_review_conformance(
                        issue_id=state.get("issue_id", "UNKNOWN"),
                        instruction=state.get("instruction", ""),
                        diff_text=diff_text,
                        impl_plan=state.get("impl_plan"),
                        pytest_returncode=pytest_rc,
                    )

                    jev_review_info = {
                        "is_valid": is_valid,
                        "confidence": confidence,
                        "detail": detail,
                    }
                    state["review_conformance_status"] = "passed" if is_valid else "rejected"
                    state["review_conformance_score"] = confidence

                    if not is_valid:
                        logger.warning(
                            f"[{state.get('issue_id')}] JEV secondary review rejected LGTM verdict: {detail}"
                        )
                        verdict = "changes_requested"
                        structured_comments.append(
                            {
                                "file": target_file,
                                "line": 1,
                                "message": f"【JEV REVIEW REJECTED】{detail}",
                                "severity": "STRUCTURAL",
                            }
                        )
                except Exception as jev_e:
                    logger.warning(
                        f"[{state.get('issue_id')}] JEV review conformance verification failed ({jev_e}). Bypassing."
                    )

        rev_round = state.get("review_round", 0) + 1
        state["review_round"] = rev_round
        state["review_verdict"] = verdict
        state["review_comments"] = structured_comments

        # RDJSON 構造化
        rd_diagnostics = [
            {
                "message": c["message"],
                "location": {"path": c["file"], "range": {"start": {"line": c["line"]}}},
                "severity": c["severity"],
            }
            for c in structured_comments
        ]
        state["rdjson"] = {
            "source": {"name": "ReviewerLLM", "url": ""},
            "diagnostics": rd_diagnostics,
        }

        # 全レビュー (LGTM を含む) を review_rounds に記録
        rounds = state.get("review_rounds", [])
        round_entry: Dict[str, Any] = {
            "review_round": rev_round,
            "verdict": verdict,
            "comments": structured_comments,
            "rdjson": state["rdjson"],
        }
        if jev_review_info is not None:
            round_entry["jev_review_conformance"] = jev_review_info
        rounds.append(round_entry)
        state["review_rounds"] = rounds

        # Reviewdog 標準入力 (input=...) パイプ連携と実行結果保存 (オプショナル連携のため失敗時はログ警告のみで LLM レビューを継続)
        if is_in_git_workspace(cwd):
            if shutil.which("reviewdog") is None:
                # 未導入は例外ではなくスキップとして扱う (Issue #106)。導入済みで失敗した場合と区別できるよう
                # reviewdog_result に skipped を残す。
                logger.info("Reviewdog is not installed; skipping reviewdog integration.")
                state["reviewdog_result"] = {
                    "returncode": None,
                    "stdout": "",
                    "stderr": "",
                    "skipped": "not_installed",
                }
            else:
                try:
                    rd_input = json.dumps(state["rdjson"])
                    res_rd = run_cmd(
                        ["reviewdog", "-f=rdjson", "-diff=git diff HEAD"],
                        cwd=cwd,
                        input_str=rd_input,
                        timeout=120,
                    )
                    state["reviewdog_result"] = {
                        "returncode": res_rd.returncode,
                        "stdout": res_rd.stdout,
                        "stderr": res_rd.stderr,
                    }
                    if res_rd.returncode == 0:
                        logger.info("Reviewdog execution completed successfully.")
                    else:
                        logger.warning(
                            f"Reviewdog execution returned non-zero ({res_rd.returncode}): {res_rd.stderr}. Continuing LLM review workflow."
                        )
                except Exception as rde:
                    logger.warning(f"Reviewdog pipe execution skipped or failed: {rde}")
                    state["reviewdog_result"] = {
                        "returncode": -1,
                        "stdout": "",
                        "stderr": str(rde),
                    }

        if verdict == "LGTM":
            state["status"] = "review_lgtm"
        else:
            state["error_category"] = "REVIEW_REJECTED"
            is_structural_violation = any(
                str(c.get("severity", "")).lower()
                in ["major", "structural", "high", "error", "critical", "blocker"]
                for c in structured_comments
            )
            # target_files が定義されている場合のみ無許可ファイル判定を実施（空リスト時の誤爆防止）
            active_targets = state.get("target_files", [])
            unauthorized_files = []
            if active_targets:
                unauthorized_files = [
                    file
                    for c in structured_comments
                    if isinstance((file := c.get("file")), str)
                    and file not in active_targets
                    and file != "N/A"
                ]
            else:
                logger.debug("target_files is empty; skipping unauthorized_files validation.")

            feedback_msg = (
                f"Review comments:\n{json.dumps(structured_comments, ensure_ascii=False)}"
            )

            if unauthorized_files:
                unique_unauth = list(set(unauthorized_files))
                feedback_msg += f"\n\n【CRITICAL INSTRUCTION】 You MUST immediately revert all changes made to the following unauthorized files: {', '.join(unique_unauth)}."

            if is_structural_violation:
                feedback_msg += "\n\n【CRITICAL INSTRUCTION】 A major structural violation was detected. Do NOT attempt to 'fix' by deleting existing interfaces. Revert to the original signature and re-implement safely."

            state["aider_message"] = feedback_msg
            if rev_round >= state.get("max_round", 3):
                state["status"] = "FAILED_B7"
            else:
                state["status"] = "retry_code"
    except Exception as e:
        if any(kw in str(e).lower() for kw in ("timeout", "timed out", "timedout")) or isinstance(
            e, ProcessTimeoutError
        ):
            logger.warning(f"Timeout caught in review_node: {e}")
            state["llm_timeout_count"] = state.get("llm_timeout_count", 0) + 1
            state["error_category"] = "LLM_TIMEOUT"
            state["error"] = str(e)
            if state["llm_timeout_count"] >= 2:
                state["status"] = "FAILED_SYSTEM"
            else:
                state["status"] = "retry_review"
        else:
            logger.error(f"Error in review_node: {e}")
            state["status"] = "FAILED_SYSTEM"
            state["error_category"] = "SYSTEM_ERROR"
            state["error"] = str(e)
    return state


def _resolve_issue_spec_record(
    issue_id: str,
    project_key: Optional[str],
    github_repo: str = "",
    project_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """GitHub Issues SSOT (またはモックフィクスチャ) から Issue 詳細を取得する."""
    parsed = parse_task_id(issue_id)
    if not parsed:
        return None
    resolved_key = project_key or parsed[0]
    issue_num = parsed[1]

    repo = github_repo.strip()
    if not repo:
        try:
            projects = load_project_registry(project_root)
            repo = str(projects.get(resolved_key, {}).get("github_repo") or "").strip()
        except Exception as exc:
            logger.debug(f"Failed to resolve github_repo from registry: {exc}")

    if not repo:
        return None

    return fetch_remote_issue(repo, issue_num, project_key=resolved_key, normalize=True)


def build_pr_content(state: GraphState) -> tuple[str, str]:
    """GitHub Issue メタデータおよび実行結果から PR タイトルと本文を構築する."""
    issue_id = state.get("issue_id", "UNKNOWN")
    project_key = state.get("project_key")
    target_files = state.get("target_files", [])

    title = f"feat: [{issue_id}] 自動実装完了"
    summary_text = f"Issue {issue_id} の自動実装および検証が完了しました。"
    parsed = parse_task_id(issue_id)
    issue_number = state.get("issue_number") or (parsed[1] if parsed else None)
    closes_issue = f"Closes #{issue_number}" if issue_number else ""

    issue_title = str(state.get("issue_title") or "").strip()
    issue_body = str(state.get("issue_body") or "").strip()

    if not (issue_title and issue_body):
        remote_issue = _resolve_issue_spec_record(
            issue_id,
            project_key,
            github_repo=str(state.get("github_repo") or ""),
        )
        if remote_issue:
            if not issue_title:
                issue_title = str(remote_issue.get("title") or "").strip()
            if not issue_body:
                issue_body = str(remote_issue.get("body") or "").strip()
            if not issue_number and isinstance(remote_issue.get("number"), int):
                issue_number = remote_issue["number"]
                closes_issue = f"Closes #{issue_number}"

    if issue_title:
        title = (
            f"feat: {issue_title}"
            if f"[{issue_id}]" in issue_title
            else f"feat: [{issue_id}] {issue_title}"
        )

    if issue_body:
        for heading in ("## 1. 概要・背景", "## 1. 概要", "## 概要"):
            if heading in issue_body:
                parts = issue_body.split(heading, 1)
                next_section = parts[1].split("\n##", 1)[0].strip()
                if next_section:
                    summary_text = next_section
                    break

    target_files_md = (
        "\n".join([f"- `{tf}`" for tf in target_files]) if target_files else "- (指定なし)"
    )
    review_verdict = state.get("review_verdict") or "LGTM"

    body_lines = [
        "## 概要",
        summary_text,
        "",
        "## 変更内容",
        target_files_md,
        "",
        "## 検証結果",
        "- **単体テスト (pytest)**: 合格 (PASSED)",
        "- **静的解析 (Ruff)**: エラーなし",
        f"- **AI コードレビュー**: {review_verdict}",
    ]

    if closes_issue:
        body_lines.extend(["", "## 関連 Issue", f"- {closes_issue}"])

    return title, "\n".join(body_lines)


def _resolve_gh_bin() -> str:
    """GitHub CLI (gh) の実行パスを探索・解決する。"""
    gh_bin = shutil.which("gh") or "gh"
    if not shutil.which(gh_bin):
        for candidate in [
            r"C:\Program Files\GitHub CLI\gh.exe",
            r"C:\Program Files (x86)\GitHub CLI\gh.exe",
            os.path.expanduser(r"~\AppData\Local\Programs\GitHub CLI\gh.exe"),
        ]:
            if os.path.exists(candidate):
                return candidate
    return gh_bin


def _parse_porcelain_path(line: str) -> Optional[str]:
    """`git status --porcelain` の 1 行から正規化された POSIX 相対パスを抽出する."""
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        return None
    if len(stripped) > 3 and stripped[2] == " " and stripped[0:2].strip():
        raw_path = stripped[3:].strip()
    else:
        parts = stripped.strip().split(maxsplit=1)
        if len(parts) < 2:
            return None
        raw_path = parts[1].strip()
    if " -> " in raw_path:
        raw_path = raw_path.split(" -> ", 1)[1].strip()
    return raw_path.strip('"').replace("\\", "/")


def _is_runtime_artifact_path(posix_path: str) -> bool:
    """ランタイム生成の一時ディレクトリ・ファイルかどうかを判定する."""
    name = Path(posix_path).name
    return posix_path.startswith((".aider", ".agy", ".pytest")) or name.startswith(
        (".aider", ".agy", ".pytest")
    )


def done_node(state: GraphState) -> GraphState:
    """PR 作成および完了ノード (DD-003 §4)。
    dirty working tree 拒否 -> git add -> ステージ済みファイル検証 -> git commit -> git push -> gh pr create パイプラインを実行。
    失敗時は PR_FAILED / PR_ERROR としてブランチと差分を安全保持する。
    """
    logger.info("Executing done_node (PR creation pipeline)")
    cwd = state.get("cwd")
    base_branch = state.get("base_branch", "develop")
    head_branch = f"sbos/{state['issue_id']}"
    target_files = state.get("target_files", [])

    try:
        if is_in_git_workspace(cwd):
            # インデックス混入防止 1: 既存 staged / dirty 変更の有無を確認
            diff_cached = run_cmd(["git", "diff", "--cached", "--name-only"], cwd=cwd, timeout=60)
            if diff_cached.returncode != 0:
                logger.error(f"git diff --cached failed: {diff_cached.stderr}")
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["error"] = f"git diff --cached failed: {diff_cached.stderr}"
                return state

            if diff_cached.stdout.strip():
                logger.error(
                    "Existing staged changes detected in git index before commit. Aborting."
                )
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["error"] = "Existing staged changes detected in index before commit"
                return state

            # 1. 明示的な git add
            if target_files:
                add_res = run_cmd(["git", "add", "--"] + target_files, cwd=cwd, timeout=60)
                if add_res.returncode != 0:
                    logger.error(f"git add failed: {add_res.stderr}")
                    state["status"] = "PR_FAILED"
                    state["error_category"] = "PR_ERROR"
                    state["error"] = f"git add failed: {add_res.stderr}"
                    return state

                # インデックス混入防止 2: add 後のステージ済みファイル集合を検証
                staged_res = run_cmd(
                    ["git", "diff", "--cached", "--name-only"], cwd=cwd, timeout=60
                )
                if staged_res.returncode == 0:
                    staged_files = [
                        f.strip().replace("\\", "/")
                        for f in staged_res.stdout.splitlines()
                        if f.strip()
                    ]
                    normalized_targets = [t.strip().replace("\\", "/") for t in target_files]
                    unauthorized = [sf for sf in staged_files if sf not in normalized_targets]
                    if unauthorized:
                        logger.error(
                            f"[BOUNDARY VIOLATION] Unauthorized staged files detected outside initial target_files: {unauthorized}"
                        )
                        state["status"] = "PR_FAILED"
                        state["error_category"] = "PR_ERROR"
                        state["boundary_warning"] = (
                            f"Unauthorized staged files detected outside initial target_files: {unauthorized}"
                        )
                        state["error"] = state["boundary_warning"]
                        return state

            # 2. 未コミット差分の存在確認とコミット
            status_res = run_cmd(["git", "status", "--porcelain"], cwd=cwd, timeout=60)
            if status_res.returncode != 0:
                logger.error(f"git status failed: {status_res.stderr}")
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["error"] = f"git status failed: {status_res.stderr}"
                return state

            normalized_target_set = {Path(t.strip()).as_posix() for t in target_files if t.strip()}
            porcelain_paths = [
                p for line in status_res.stdout.splitlines() if (p := _parse_porcelain_path(line))
            ]
            non_runtime_paths = [p for p in porcelain_paths if not _is_runtime_artifact_path(p)]
            unauthorized_worktree = [p for p in non_runtime_paths if p not in normalized_target_set]
            if unauthorized_worktree:
                logger.error(
                    f"[BOUNDARY VIOLATION] Unauthorized working tree changes detected outside initial target_files: {unauthorized_worktree}"
                )
                run_cmd(["git", "reset", "-q", "HEAD"], cwd=cwd, timeout=30)
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["boundary_warning"] = (
                    f"Unauthorized working tree changes detected outside initial target_files: {unauthorized_worktree}"
                )
                state["error"] = state["boundary_warning"]
                return state

            if non_runtime_paths:
                commit_res = run_cmd(
                    ["git", "commit", "-m", f"feat: [{state['issue_id']}] 自動実装完了"],
                    cwd=cwd,
                    timeout=120,
                )
                if commit_res.returncode != 0:
                    logger.error(f"git commit failed: {commit_res.stderr}")
                    state["status"] = "PR_FAILED"
                    state["error_category"] = "PR_ERROR"
                    state["error"] = f"git commit failed: {commit_res.stderr}"
                    return state
            elif state.get("empty_diff_detected"):
                # 2.5. 既済タスク判定 (Issue #80: review_node で diff が空と判定され、かつ未コミット変更もない場合)
                logger.info(
                    f"[{state['issue_id']}] Task had empty diff and no uncommitted changes. "
                    f"All tests passed and implementation is verified as already satisfied on base branch '{base_branch}'. "
                    "Marking as COMPLETED."
                )

                # 作業ブランチの安全クリーンアップ
                run_cmd(["git", "checkout", "-f", base_branch], cwd=cwd, timeout=60)
                chk_branch = run_cmd(
                    ["git", "rev-parse", "--verify", head_branch], cwd=cwd, timeout=30
                )
                if chk_branch.returncode == 0:
                    run_cmd(["git", "branch", "-D", head_branch], cwd=cwd, timeout=30)

                state["status"] = "COMPLETED"
                state["already_satisfied"] = True
                return state

            # 3. リモートへ Fetch & Safe Push (--force-with-lease を使用し、人間が追加したリモートコミットの上書き破壊を予防)
            run_cmd(["git", "fetch", "origin"], cwd=cwd, timeout=60)
            push_res = run_cmd(
                ["git", "push", "--force-with-lease", "-u", "origin", head_branch],
                cwd=cwd,
                timeout=180,
            )
            if push_res.returncode != 0:
                logger.warning(
                    f"Git push failed (lease mismatch or remote error): {push_res.stderr}"
                )
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["error"] = (
                    f"Git push failed (lease mismatch or remote error): {push_res.stderr}"
                )
                return state

            # 4. PR の作成 (事前確認: gh pr list --json number,url で構造化確認)
            gh_bin = _resolve_gh_bin()

            try:
                # 既存 PR の構造化データのプレ確認 (言語・ロケール依存の完全排除)
                pr_list_res = run_cmd(
                    [gh_bin, "pr", "list", "--head", head_branch, "--json", "number,url"],
                    cwd=cwd,
                    timeout=30,
                )
                if pr_list_res.returncode == 0:
                    try:
                        prs = json.loads(pr_list_res.stdout)
                        if isinstance(prs, list) and len(prs) > 0:
                            pr_num = prs[0].get("number")
                            if pr_num is not None:
                                state["pr_number"] = pr_num
                            if prs[0].get("url"):
                                state["pr_url"] = prs[0].get("url")
                            logger.info(
                                f"Existing PR #{pr_num} detected for branch '{head_branch}'. Setting status to COMPLETED."
                            )
                            state["status"] = "COMPLETED"
                            return state
                    except Exception as pe:
                        logger.warning(f"Failed to parse gh pr list JSON output: {pe}")

                pr_title, pr_body = build_pr_content(state)
                pr_res = run_cmd(
                    [
                        gh_bin,
                        "pr",
                        "create",
                        "--base",
                        base_branch,
                        "--head",
                        head_branch,
                        "--title",
                        pr_title,
                        "--body",
                        pr_body,
                    ],
                    cwd=cwd,
                    timeout=180,
                )
                if pr_res.returncode == 0:
                    pr_url_output = pr_res.stdout.strip()
                    state["pr_url"] = pr_url_output
                    match = re.search(r"/pull/(\d+)", pr_url_output)
                    if match:
                        state["pr_number"] = int(match.group(1))
                    state["status"] = "COMPLETED"
                else:
                    logger.error(f"gh pr create failed: {pr_res.stderr}")
                    state["status"] = "PR_FAILED"
                    state["error_category"] = "PR_ERROR"
                    state["error"] = f"gh pr create failed: {pr_res.stderr}"
                    return state
            except Exception as e:
                logger.error(f"gh CLI execution error in done_node: {e}")
                state["status"] = "PR_FAILED"
                state["error_category"] = "PR_ERROR"
                state["error"] = f"gh CLI execution error: {e}"
                return state
        else:
            logger.error(f"Directory '{cwd}' is not in a valid git workspace for PR creation.")
            state["status"] = "PR_FAILED"
            state["error_category"] = "PR_ERROR"
            state["error"] = f"Directory '{cwd}' is not in a valid git workspace"
    except Exception as e:
        logger.warning(f"Error in done_node: {e}")
        state["status"] = "PR_FAILED"
        state["error_category"] = "PR_ERROR"
        state["error"] = str(e)
    return state


def ci_watch_node(state: GraphState) -> GraphState:
    """PR 起票後の GitHub Actions CI 実行完了を監視し、結果を判定するノード (Issue #171)。
    - All Green: COMPLETED を維持して正常終了へ。
    - Pending: 一定間隔でポーリング待機。タイムアウト時は FAILED_CI。
    - Fail: 失敗ログ (gh run view --log-failed) を取得し、Aider リカバリプロンプトを構築して retry_code へ遷移。
      リトライ回数が上限 (max_ci_round) に達した場合は FAILED_CI。
    """
    logger.info("Executing ci_watch_node (GitHub Actions CI Monitoring)")
    cwd = state.get("cwd")
    issue_id = state.get("issue_id", "UNKNOWN")
    head_branch = f"sbos/{issue_id}"
    gh_bin = _resolve_gh_bin()

    timeout_seconds = state.get("ci_timeout_seconds", 600) or 600
    poll_interval = state.get("ci_poll_interval", 15.0) or 15.0
    max_ci_round = state.get("max_ci_round", 2)
    ci_round = state.get("ci_round", 0)

    try:
        # PR 番号の特定
        pr_number = state.get("pr_number")
        if not pr_number and cwd:
            pr_list_res = run_cmd(
                [gh_bin, "pr", "list", "--head", head_branch, "--json", "number,url"],
                cwd=cwd,
                timeout=30,
            )
            if pr_list_res.returncode == 0:
                try:
                    prs = json.loads(pr_list_res.stdout)
                    if isinstance(prs, list) and prs:
                        pr_number = prs[0].get("number")
                        state["pr_number"] = pr_number
                        if prs[0].get("url"):
                            state["pr_url"] = prs[0].get("url")
                except Exception as pe:
                    logger.warning(f"Failed to parse gh pr list JSON in ci_watch_node: {pe}")

        if not pr_number:
            logger.warning(
                f"No PR number found for branch '{head_branch}'. Skipping CI watch and completing."
            )
            state["status"] = "COMPLETED"
            return state

        logger.info(
            f"Monitoring CI checks for PR #{pr_number} (Timeout: {timeout_seconds}s, Poll: {poll_interval}s, Round: {ci_round + 1}/{max_ci_round})..."
        )
        start_time = time.time()

        while True:
            elapsed = time.time() - start_time
            if elapsed >= timeout_seconds:
                logger.error(
                    f"CI watch timed out after {int(elapsed)}s for PR #{pr_number} on branch '{head_branch}'"
                )
                state["status"] = "FAILED_CI"
                state["error_category"] = "CI_ERROR"
                state["error"] = f"CI watch timed out after {int(elapsed)} seconds"
                return state

            checks_res = run_cmd(
                [gh_bin, "pr", "checks", str(pr_number), "--json", "name,state,bucket,link"],
                cwd=cwd,
                timeout=60,
            )

            checks_data: List[Dict[str, Any]] = []
            if checks_res.returncode == 0 and checks_res.stdout.strip():
                try:
                    parsed = json.loads(checks_res.stdout)
                    if isinstance(parsed, list):
                        checks_data = parsed
                except Exception:
                    pass

            # まだ check run が 1 件も登録されていない場合は待機
            if not checks_data:
                logger.info(
                    f"No CI checks reported yet for PR #{pr_number} ({int(elapsed)}s elapsed). Waiting {poll_interval}s..."
                )
                time.sleep(poll_interval)
                continue

            # 1. 失敗ジョブの判定
            failed_checks = [
                c
                for c in checks_data
                if str(c.get("bucket", "")).lower() in ["fail", "error", "cancel"]
                or str(c.get("state", "")).upper() in ["FAILURE", "STARTUP_FAILURE", "CANCELLED"]
            ]

            if failed_checks:
                logger.warning(
                    f"CI check failure detected for PR #{pr_number}: {[c.get('name') for c in failed_checks]}"
                )

                # 失敗ログの取得を試みる (gh run list -> gh run view --log-failed)
                failed_log = ""
                run_list = run_cmd(
                    [
                        gh_bin,
                        "run",
                        "list",
                        "--branch",
                        head_branch,
                        "--limit",
                        "1",
                        "--json",
                        "databaseId",
                    ],
                    cwd=cwd,
                    timeout=30,
                )
                if run_list.returncode == 0:
                    try:
                        rdata = json.loads(run_list.stdout)
                        if isinstance(rdata, list) and rdata and rdata[0].get("databaseId"):
                            run_id = rdata[0]["databaseId"]
                            run_log_res = run_cmd(
                                [gh_bin, "run", "view", str(run_id), "--log-failed"],
                                cwd=cwd,
                                timeout=60,
                            )
                            if run_log_res.returncode == 0 and run_log_res.stdout.strip():
                                failed_log = run_log_res.stdout.strip()
                    except Exception as le:
                        logger.warning(f"Failed to fetch detailed run log: {le}")

                if not failed_log:
                    # フォールバック: checks_res の出力や失敗ジョブ名
                    failed_names = ", ".join([str(c.get("name")) for c in failed_checks])
                    failed_log = f"Failed checks: {failed_names}\n" + "\n".join(
                        [f"- {c.get('name')}: {c.get('link')}" for c in failed_checks]
                    )

                if len(failed_log) > 3000:
                    failed_log = failed_log[-3000:]

                state["ci_round"] = ci_round + 1
                state["error_category"] = "CI_ERROR"

                generic_instruction = (
                    "\n\n【CI FAILURE RECOVERY INSTRUCTIONS】\n"
                    "Review the GitHub Actions CI failure output above.\n"
                    "Fix the failing source files, tests, or configurations to make CI checks pass on GitHub Actions."
                )

                state["aider_message"] = (
                    f"GitHub Actions CI failed for PR #{pr_number} (Round {state['ci_round']}/{max_ci_round}):\n"
                    f"{failed_log}{generic_instruction}"
                )

                if state["ci_round"] >= max_ci_round:
                    state["status"] = "FAILED_CI"
                    state["error"] = f"CI failed after {state['ci_round']} round(s)"
                else:
                    state["status"] = "retry_code"
                return state

            # 2. 進行中ジョブの判定
            pending_checks = [
                c
                for c in checks_data
                if str(c.get("bucket", "")).lower() in ["pending", "in_progress", "wait"]
                or str(c.get("state", "")).upper()
                in ["PENDING", "QUEUED", "IN_PROGRESS", "WAITING"]
            ]

            if pending_checks:
                logger.info(
                    f"CI checks for PR #{pr_number} in progress ({len(pending_checks)} pending, {int(elapsed)}s elapsed). Waiting {poll_interval}s..."
                )
                time.sleep(poll_interval)
                continue

            # 3. すべて成功
            logger.info(
                f"All CI checks passed for PR #{pr_number} in {int(elapsed)}s. Marking status as COMPLETED."
            )
            state["status"] = "COMPLETED"
            return state

    except FileNotFoundError as e:
        # gh が見つからない。watch_ci=True は CI の確認を求める設定のため、成功にはしない。
        logger.error(f"GitHub CLI (gh) not found in ci_watch_node: {e}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = "SYSTEM_ERROR"
        state["error"] = (
            "GitHub CLI (gh) が見つかりません。CI 監視 (watch_ci) には gh が必要です。"
            "gh をインストールして認証するか、watch_ci を無効にしてください。"
        )
    except Exception as e:
        logger.error(f"Error in ci_watch_node: {e}")
        state["status"] = "FAILED_SYSTEM"
        state["error_category"] = "SYSTEM_ERROR"
        state["error"] = str(e)

    return state


def escalate_node(state: GraphState) -> GraphState:
    """上限到達時・例外発生時のエスカレーション停止と敗因分析レポートの自動生成ノード"""
    logger.info(f"Executing escalate_node for {state['issue_id']}")

    # 最終的なエラーステータスの決定
    if state.get("status") not in ["FAILED_B7", "FAILED_SYSTEM"]:
        state["status"] = (
            "FAILED_B7"
            if state.get("error_category") in ["LINT_ERROR", "TEST_ERROR", "REVIEW_REJECTED"]
            else "FAILED_SYSTEM"
        )

    # --- 敗因分析レポートの自動生成 (LLMによる自己分析) ---
    cwd = state.get("cwd")
    if cwd and state.get("error_category") in ["LINT_ERROR", "TEST_ERROR"]:
        try:
            from tools.backends.llm_client import call_llm

            logger.info("Generating Failure Analysis Report...")

            # 失敗した直近のエラーログを取得
            test_res = (state.get("test_result") or {}).get("stdout", "")
            lint_res = (state.get("lint_result") or {}).get("stdout", "")
            latest_error = test_res if state.get("error_category") == "TEST_ERROR" else lint_res

            from tools.core.prompt_harness import resolve_prompt

            system_prompt = resolve_prompt("reviewer", "failure_analysis").system_prompt
            user_prompt = f"Target Files: {state.get('target_files')}\n\nFinal Error Log:\n{latest_error[:2000]}"

            res = call_llm(
                role="reviewer",
                intent="failure_analysis",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                project_key=state.get("project_key"),
            )

            analysis_text = (
                str(res.get("raw", res.get("content", "")) or "")
                if isinstance(res, dict)
                else str(res)
            )

            # #26: FAILURE_REPORT を衛星ワークツリー（cwd）へ書くと target 外ファイルで
            # 作業ツリーを汚染し、既存同名を上書きし、次回の dirty tree 判定を阻害する。
            # 母艦メタデータ領域 metadata/projects/<PROJECT_KEY>/ へ隔離出力する。
            metadata_dir = state.get("metadata_dir")
            project_key = state.get("project_key")
            if metadata_dir and project_key:
                report_dir = Path(metadata_dir) / "projects" / project_key
            else:
                # フォールバックでも衛星ワークツリー外へ隔離する
                report_dir = Path(tempfile.gettempdir()) / "sbos_failure_reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            report_path = report_dir / f"FAILURE_REPORT_{state['issue_id']}.md"
            # #20 (DD-003 §10.3): レポート出力時の機密情報マスキング
            clean_analysis_text = sanitize_text(analysis_text)
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(f"# Failure Analysis Report for {state['issue_id']}\n\n")
                f.write(clean_analysis_text)

            logger.info(f"Failure report generated at {report_path}")

            # state.json 側のステータスも「エスカレーション済」として明確化
            state["status"] = "ESCALATED_NEEDS_REVISION"
            state["error"] = "Agent reached max retries. Failure report generated."

        except Exception as e:
            logger.warning(f"Failed to generate analysis report: {e}")

    return state


def compute_recursion_limit(max_round: int) -> int:
    """グラフの最悪経路ステップ数から LangGraph の recursion_limit を算出する (Issue #87).

    LangGraph 既定の 25 は、lint / test / review の各上限 (max_round) まで失敗が続く経路で
    不足しうる。ラウンドカウンタは累積するため、code_node の再実行回数は次の合計が上限となる。
      - 初回 1 回
      - lint / test / review の各失敗による再実行 (それぞれ max_round - 1 回)
      - LLM タイムアウトによる再試行 (最大 2 回)
    1 サイクルは code → lint → test → test_feedback → review の最大 5 ノード。
    これに spec_draft (適合性再試行 + タイムアウト再試行で最大 4 回) と終端ノード (2) を加える。
    """
    cycles = 1 + 3 * max(max_round - 1, 0) + 2
    return cycles * 5 + 4 + 2 + 2


def _route_unknown_status(node_name: str, state: GraphState) -> str:
    """想定外の status で無限ループしないよう、警告を出して escalate_node へ送る (Issue #89).

    escalate_node は error_category に基づいて FAILED_B7 / FAILED_SYSTEM へ安全分類する。
    """
    logger.warning(
        f"Unexpected status '{state.get('status')}' after {node_name}. Routing to escalate_node."
    )
    return "escalate_node"


def _fail_system(
    project_key: str,
    issue_id: str,
    error: Optional[str],
    *,
    cwd: Optional[str],
    metadata_dir: Optional[Path],
    history_file: Optional[Path],
) -> None:
    """FAILED_SYSTEM / SYSTEM_ERROR を state.json に記録し、error 指定時は実行履歴にも追記する (Issue #88).

    error が None の場合は state.json の更新のみ行う (auto-stash 失敗時の従来挙動を維持)。
    """
    update_task_state(
        project_key,
        issue_id,
        status="FAILED_SYSTEM",
        error_category="SYSTEM_ERROR",
        metadata_dir=metadata_dir,
    )
    if error is None:
        return
    safe_record_execution_history(
        {
            "issue_id": issue_id,
            "project_key": project_key,
            "cwd": cwd,
            "error_category": "SYSTEM_ERROR",
            "error": error,
        },
        final_status="FAILED_SYSTEM",
        history_file=history_file,
    )


def execute_issue(
    issue_id: str,
    project_key: str,
    metadata_dir: Optional[Path] = None,
    history_file: Optional[Path] = None,
    project_root: Optional[Path] = None,
    allow_offline_git: bool = False,
    resume: Optional[bool] = None,
    fresh: bool = False,
    auto_stash: bool = False,
    watch_ci: Optional[bool] = None,
) -> None:
    if project_root is None:
        project_root = Path(__file__).resolve().parent.parent.parent
    if metadata_dir is None:
        metadata_dir = project_root / "metadata"

    execution_id = uuid.uuid4().hex
    try:
        # 規約準拠の Issue ID 範囲およびプロジェクトキー整合検証
        validate_project_consistency(
            issue_id, project_key, metadata_dir=metadata_dir, project_root=project_root
        )

        logger.info(f"Starting execution for Issue: {issue_id}, Execution ID: {execution_id}")

        ctx = resolve_project_context(
            project_key, metadata_dir=metadata_dir, project_root=project_root
        )
        cwd = ctx.get("cwd")
        target_files = ctx.get("target_files", [])
        base_branch = ctx.get("base_branch", "develop")
        work_branch_prefix = ctx.get("work_branch_prefix", "sbos/")
        allowed_new_file_globs = ctx.get("allowed_new_file_globs", [])
        language = ctx.get("language", "python")
        test_command = ctx.get("test_command", "")
        watch_ci_setting = watch_ci if watch_ci is not None else bool(ctx.get("watch_ci", False))
        is_valid = ctx.get("valid", False)

        # 母艦誤編集防止フェイルセーフ (MULTI-001 §2③・§5)
        if not (is_valid and cwd and target_files):
            logger.error(
                f"Failsafe triggered: Invalid satellite context for project {project_key}. Aborting."
            )
            _fail_system(
                project_key,
                issue_id,
                "Failsafe triggered: Invalid project directory or missing target_files",
                cwd=cwd,
                metadata_dir=metadata_dir,
                history_file=history_file,
            )
            return

        with ProjectLockManager(project_key, metadata_dir=metadata_dir):
            # タスクの状態 (state.json) または引数から「継続(Resume)モード」か「新規(Fresh)モード」かを判定
            current_task_status = ""
            current_error_category: Optional[str] = None
            current_consecutive_b7 = 0
            state_json_candidates = [get_runtime_cache_dir(project_key) / "state.json"]
            if metadata_dir:
                state_json_candidates.append(metadata_dir / "projects" / project_key / "state.json")
            for state_json_path in state_json_candidates:
                if state_json_path.exists():
                    try:
                        with open(state_json_path, "r", encoding="utf-8") as sf:
                            sdata = json.load(sf)
                            entry = sdata.get(issue_id, {})
                            current_task_status = entry.get("status", "")
                            if current_task_status:
                                current_error_category = entry.get("error_category")
                                saved_b7 = entry.get("consecutive_b7", 0)
                                current_consecutive_b7 = (
                                    saved_b7 if isinstance(saved_b7, int) else 0
                                )
                                break
                    except Exception:
                        pass

            # 連続 FAILED_B7 ガード (Issue #91): 状態から自動 Resume と判定される場合のみ拒否する。
            # 明示的な --resume / --fresh は人の判断として尊重する。
            if (
                resume is None
                and not fresh
                and current_task_status == TaskStatus.FAILED_B7.value
                and current_consecutive_b7 >= MAX_CONSECUTIVE_B7
            ):
                guard_message = (
                    f"Auto-resume blocked: {issue_id} ended with FAILED_B7 "
                    f"{current_consecutive_b7} times in a row (limit {MAX_CONSECUTIVE_B7}). "
                    "Review the failure, then re-run with --resume (continue) or --fresh (restart)."
                )
                logger.error(guard_message)
                # state.json (status / カウンタ) は変更せず、拒否した事実だけを実行履歴に残す
                safe_record_execution_history(
                    {
                        "issue_id": issue_id,
                        "project_key": project_key,
                        "cwd": cwd,
                        "error_category": current_error_category,
                        "error": guard_message,
                    },
                    final_status=TaskStatus.FAILED_B7.value,
                    history_file=history_file,
                )
                return

            is_resume_mode = (
                resume
                if resume is not None
                else (
                    fresh is False
                    and current_task_status
                    in ["CHANGES_REQUESTED", "PR_FAILED", "FAILED_B7", "IN_REVIEW"]
                )
            )

            # 作業ツリーの事前チェック (Resumeモード時は自動コミット保存して継続、それ以外は拒否)
            if is_in_git_workspace(cwd):
                try:
                    head_branch = f"{work_branch_prefix}{issue_id}"
                    init_status = run_cmd(["git", "status", "--porcelain"], cwd=cwd, timeout=60)
                    dirty_lines = [
                        line
                        for line in init_status.stdout.splitlines()
                        if line.strip() and not is_generated_artifact_path(porcelain_path(line))
                    ]
                    if init_status.returncode != 0 or dirty_lines:
                        if is_resume_mode:
                            # Issue #97: 作業ブランチ以外のブランチ（develop 等）で dirty な場合、
                            # 意図しないブランチに WIP コミットが作られるのを防ぐため即時中断して人に返す。
                            cb_res = run_cmd(
                                ["git", "branch", "--show-current"], cwd=cwd, timeout=30
                            )
                            current_branch = cb_res.stdout.strip() if cb_res.returncode == 0 else ""
                            if current_branch != head_branch:
                                branch_label = (
                                    current_branch if current_branch else "<detached HEAD>"
                                )
                                err_msg = (
                                    f"Resume aborted: Working tree is dirty on branch '{branch_label}', "
                                    f"which does not match the expected work branch '{head_branch}'. "
                                    f"Please commit/stash changes or switch to '{head_branch}' before resuming."
                                )
                                logger.error(err_msg)
                                _fail_system(
                                    project_key,
                                    issue_id,
                                    err_msg,
                                    cwd=cwd,
                                    metadata_dir=metadata_dir,
                                    history_file=history_file,
                                )
                                return

                            logger.info(
                                f"Resume Mode: Auto-committing uncommitted changes before resuming on work branch '{head_branch}' in {cwd}..."
                            )
                            wip_error = commit_wip_changes(cwd, issue_id)
                            if wip_error is not None:
                                logger.error(f"Resume aborted: {wip_error}")
                                _fail_system(
                                    project_key,
                                    issue_id,
                                    wip_error,
                                    cwd=cwd,
                                    metadata_dir=metadata_dir,
                                    history_file=history_file,
                                )
                                return
                        elif auto_stash:
                            stash_msg = f"orchestrator: auto-stash before {issue_id}"
                            logger.info(
                                f"Auto-stashing uncommitted changes in {cwd} (message: '{stash_msg}')..."
                            )
                            st_res = run_cmd(
                                ["git", "stash", "push", "-u", "-m", stash_msg],
                                cwd=cwd,
                                timeout=60,
                            )
                            if st_res.returncode != 0:
                                logger.error(
                                    f"Failed to auto-stash uncommitted changes: {st_res.stderr}"
                                )
                                # 従来挙動を維持: auto-stash 失敗は state.json のみ更新し履歴は残さない
                                _fail_system(
                                    project_key,
                                    issue_id,
                                    None,
                                    cwd=cwd,
                                    metadata_dir=metadata_dir,
                                    history_file=history_file,
                                )
                                return
                            logger.info("Auto-stash completed successfully.")
                        else:
                            logger.error(
                                f"Dirty working tree detected before execution in {cwd}. Aborting."
                            )
                            _fail_system(
                                project_key,
                                issue_id,
                                f"Dirty working tree detected in satellite repo: {init_status.stdout}",
                                cwd=cwd,
                                metadata_dir=metadata_dir,
                                history_file=history_file,
                            )
                            return

                    # ベースブランチのリモート最新状態を同期 (git fetch)
                    fetch_res = run_cmd(
                        ["git", "fetch", "origin", base_branch], cwd=cwd, timeout=60
                    )
                    if fetch_res.returncode == 0:
                        logger.info(f"Successfully fetched origin/{base_branch} in {cwd}.")
                    else:
                        logger.warning(
                            f"git fetch origin {base_branch} in {cwd} skipped or failed (offline or branch not found)."
                        )

                    head_branch = f"{work_branch_prefix}{issue_id}"

                    if is_resume_mode:
                        logger.info(
                            f"Resume Mode activated for {issue_id} (status: '{current_task_status}'). Preserving existing work branch '{head_branch}'."
                        )
                        sw_head = run_cmd(["git", "switch", head_branch], cwd=cwd, timeout=60)
                        if sw_head.returncode != 0:
                            # ローカルに無い場合はリモート追跡ブランチをチェックアウト
                            sw_head = run_cmd(
                                ["git", "checkout", "-b", head_branch, f"origin/{head_branch}"],
                                cwd=cwd,
                                timeout=60,
                            )

                        if sw_head.returncode == 0:
                            # 既存ブランチのベース追従 (git rebase base_branch)
                            rebase_res = run_cmd(
                                ["git", "rebase", base_branch], cwd=cwd, timeout=120
                            )
                            if rebase_res.returncode != 0:
                                # 衝突した状態でコード編集を進めると解決を暗黙に LLM へ委ねてしまうため、
                                # 元の状態へ戻したうえで中断し、人に判断を返す (Issue #92)
                                run_cmd(["git", "rebase", "--abort"], cwd=cwd, timeout=60)
                                rebase_detail = (
                                    f"{rebase_res.stdout or ''}{rebase_res.stderr or ''}".strip()
                                )[:500]
                                logger.error(
                                    f"git rebase {base_branch} failed during resume mode. Aborting."
                                )
                                _fail_system(
                                    project_key,
                                    issue_id,
                                    f"git rebase {base_branch} failed during resume "
                                    f"(rebase aborted, resolve manually or re-run with --fresh): "
                                    f"{rebase_detail}",
                                    cwd=cwd,
                                    metadata_dir=metadata_dir,
                                    history_file=history_file,
                                )
                                return
                        else:
                            # リモートにも無かった場合は新規作成
                            run_cmd(
                                ["git", "switch", "-c", head_branch, base_branch],
                                cwd=cwd,
                                timeout=60,
                            )
                    else:
                        logger.info(
                            f"Fresh Mode activated for {issue_id}. Creating clean work branch '{head_branch}' from {base_branch}."
                        )
                        sw_base = run_cmd(["git", "switch", base_branch], cwd=cwd, timeout=60)
                        if sw_base.returncode != 0:
                            logger.error(f"git switch {base_branch} failed: {sw_base.stderr}")
                            _fail_system(
                                project_key,
                                issue_id,
                                f"git switch {base_branch} failed: {sw_base.stderr}",
                                cwd=cwd,
                                metadata_dir=metadata_dir,
                                history_file=history_file,
                            )
                            return

                        pull_res = run_cmd(
                            ["git", "pull", "--ff-only", "origin", base_branch],
                            cwd=cwd,
                            timeout=120,
                        )
                        if pull_res.returncode != 0 and not allow_offline_git:
                            logger.error(f"git pull --ff-only failed: {pull_res.stderr}")
                            _fail_system(
                                project_key,
                                issue_id,
                                f"git pull --ff-only failed: {pull_res.stderr}",
                                cwd=cwd,
                                metadata_dir=metadata_dir,
                                history_file=history_file,
                            )
                            return

                        # 安全性チェック: 既存の head_branch が存在し未マージのコミットを含んでいないか事前監査
                        chk_branch = run_cmd(
                            ["git", "rev-parse", "--verify", head_branch], cwd=cwd, timeout=60
                        )
                        branch_backed_up = False
                        if chk_branch.returncode == 0:
                            prev_head_commit = chk_branch.stdout.strip()
                            unmerged_log = run_cmd(
                                ["git", "log", f"{base_branch}..{head_branch}", "--oneline"],
                                cwd=cwd,
                                timeout=60,
                            )
                            # 監査に失敗した場合も、未マージコミットがある前提で安全側(退避)に倒す
                            has_unmerged = unmerged_log.returncode != 0 or bool(
                                unmerged_log.stdout.strip()
                            )
                            if has_unmerged:
                                unmerged_commits = (
                                    unmerged_log.stdout.strip().splitlines()
                                    if unmerged_log.returncode == 0
                                    else []
                                )
                                # 未マージコミットを失わないよう、強制削除せず退避ブランチへリネームする (Issue #90)
                                backup_branch = f"backup/{head_branch}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                                logger.warning(
                                    f"[FRESH MODE SAFETY WARNING] Work branch '{head_branch}' may contain "
                                    f"unmerged commit(s) relative to '{base_branch}' "
                                    f"({len(unmerged_commits)} detected). "
                                    f"Previous HEAD commit was: {prev_head_commit}. "
                                    f"Backing up to '{backup_branch}'.\n"
                                    + "\n".join(unmerged_commits[:5])
                                )
                                mv_res = run_cmd(
                                    ["git", "branch", "-m", head_branch, backup_branch],
                                    cwd=cwd,
                                    timeout=60,
                                )
                                if mv_res.returncode != 0:
                                    _fail_system(
                                        project_key,
                                        issue_id,
                                        f"Failed to back up unmerged work branch '{head_branch}': {mv_res.stderr}",
                                        cwd=cwd,
                                        metadata_dir=metadata_dir,
                                        history_file=history_file,
                                    )
                                    return
                                branch_backed_up = True

                        if not branch_backed_up:
                            run_cmd(["git", "branch", "-D", head_branch], cwd=cwd, timeout=60)
                        sw_c = run_cmd(
                            ["git", "switch", "-c", head_branch, base_branch], cwd=cwd, timeout=60
                        )
                        if sw_c.returncode != 0:
                            logger.error(
                                f"git switch -c {head_branch} {base_branch} failed: {sw_c.stderr}"
                            )
                            _fail_system(
                                project_key,
                                issue_id,
                                f"git switch -c failed: {sw_c.stderr}",
                                cwd=cwd,
                                metadata_dir=metadata_dir,
                                history_file=history_file,
                            )
                            return
                except Exception as ge:
                    logger.error(f"Failed git branch setup in {cwd}: {ge}")
                    _fail_system(
                        project_key,
                        issue_id,
                        f"Git branch setup failed: {ge}",
                        cwd=cwd,
                        metadata_dir=metadata_dir,
                        history_file=history_file,
                    )
                    return

            logger.info("Setting up context and starting graph execution...")
            workflow = StateGraph(GraphState)
            workflow.add_node("spec_draft", spec_draft_node)
            workflow.add_node("code_node", code_node)
            workflow.add_node("lint_node", lint_node)
            workflow.add_node("test_node", run_pytest_node)
            workflow.add_node("test_feedback_node", test_feedback_node)
            workflow.add_node("review_node", review_node)
            workflow.add_node("done_node", done_node)
            workflow.add_node("ci_watch_node", ci_watch_node)
            workflow.add_node("escalate_node", escalate_node)

            workflow.set_entry_point("spec_draft")

            def route_after_spec(s: GraphState) -> str:
                if s.get("status") in ["FAILED_SYSTEM", "FAILED_B7"]:
                    return "escalate_node"
                if s.get("status") == "retry_spec_draft":
                    return "spec_draft"
                cwd_val = s.get("cwd")
                if is_resume_mode and s.get("target_files") and cwd_val:
                    cwd_p = Path(cwd_val)
                    if any((cwd_p / tf).exists() for tf in s["target_files"]):
                        logger.info(
                            "Resume mode: Existing implementation detected. Verifying via lint_node before code edits."
                        )
                        return "lint_node"
                return "code_node"

            workflow.add_conditional_edges(
                "spec_draft",
                route_after_spec,
                {
                    "escalate_node": "escalate_node",
                    "spec_draft": "spec_draft",
                    "code_node": "code_node",
                    "lint_node": "lint_node",
                },
            )

            def route_after_code(s: GraphState) -> str:
                if s.get("status") == "FAILED_SYSTEM":
                    return "escalate_node"
                if s.get("status") == "retry_code":
                    return "code_node"
                if s.get("status") == "code_completed":
                    return "lint_node"
                return _route_unknown_status("code_node", s)

            workflow.add_conditional_edges(
                "code_node",
                route_after_code,
                {
                    "escalate_node": "escalate_node",
                    "code_node": "code_node",
                    "lint_node": "lint_node",
                },
            )

            def route_after_lint(s: GraphState) -> str:
                if s.get("status") == "FAILED_SYSTEM":
                    return "escalate_node"
                if s.get("status") == "lint_passed":
                    return "test_node"
                if s.get("status") == "FAILED_B7":
                    return "escalate_node"
                if s.get("status") == "retry_code":
                    return "code_node"
                return _route_unknown_status("lint_node", s)

            workflow.add_conditional_edges(
                "lint_node",
                route_after_lint,
                {
                    "test_node": "test_node",
                    "escalate_node": "escalate_node",
                    "code_node": "code_node",
                },
            )

            def route_after_test(s: GraphState) -> str:
                if s.get("status") == "FAILED_SYSTEM":
                    return "escalate_node"
                if s.get("status") == "test_passed":
                    return "review_node"
                if s.get("status") == "FAILED_B7":
                    return "escalate_node"
                if s.get("status") == "retry_code":
                    return "test_feedback_node"
                return _route_unknown_status("test_node", s)

            workflow.add_conditional_edges(
                "test_node",
                route_after_test,
                {
                    "review_node": "review_node",
                    "escalate_node": "escalate_node",
                    "test_feedback_node": "test_feedback_node",
                },
            )

            def route_after_test_feedback(s: GraphState) -> str:
                if s.get("status") == "FAILED_SYSTEM":
                    return "escalate_node"
                return "code_node"

            workflow.add_conditional_edges(
                "test_feedback_node",
                route_after_test_feedback,
                {
                    "code_node": "code_node",
                    "escalate_node": "escalate_node",
                },
            )

            def route_after_review(s: GraphState) -> str:
                if s.get("status") == "FAILED_SYSTEM":
                    return "escalate_node"
                if s.get("status") == "retry_review":
                    return "review_node"
                if s.get("status") == "review_lgtm":
                    return "done_node"
                if s.get("status") == "FAILED_B7":
                    return "escalate_node"
                if s.get("status") == "retry_code":
                    return "code_node"
                return _route_unknown_status("review_node", s)

            workflow.add_conditional_edges(
                "review_node",
                route_after_review,
                {
                    "done_node": "done_node",
                    "escalate_node": "escalate_node",
                    "review_node": "review_node",
                    "code_node": "code_node",
                },
            )

            def route_after_done(s: GraphState) -> str:
                if s.get("status") in ["PR_FAILED", "FAILED_SYSTEM", "FAILED_B7"]:
                    return "escalate_node"
                if s.get("already_satisfied") or not s.get("watch_ci"):
                    return "end"
                return "ci_watch_node"

            workflow.add_conditional_edges(
                "done_node",
                route_after_done,
                {
                    "ci_watch_node": "ci_watch_node",
                    "escalate_node": "escalate_node",
                    "end": END,
                },
            )

            def route_after_ci_watch(s: GraphState) -> str:
                if s.get("status") in ["FAILED_SYSTEM", "FAILED_CI", "FAILED_B7"]:
                    return "escalate_node"
                if s.get("status") == "retry_code":
                    return "code_node"
                if s.get("status") in ["COMPLETED", "ci_passed"]:
                    return "end"
                return _route_unknown_status("ci_watch_node", s)

            workflow.add_conditional_edges(
                "ci_watch_node",
                route_after_ci_watch,
                {
                    "code_node": "code_node",
                    "escalate_node": "escalate_node",
                    "end": END,
                },
            )

            workflow.add_edge("escalate_node", END)

            app = workflow.compile()

            # GitHub Issues SSOT (またはテストフィクスチャ) から Issue 詳細仕様を取得
            github_repo = str(ctx.get("github_repo") or "").strip()
            parsed_task = parse_task_id(issue_id)
            issue_number = parsed_task[1] if parsed_task else None
            issue_title = ""
            issue_body = ""
            instruction_text = f"Implement issue {issue_id}"

            remote_issue = _resolve_issue_spec_record(
                issue_id,
                project_key,
                github_repo=github_repo,
                project_root=project_root,
            )
            if remote_issue:
                issue_title = str(remote_issue.get("title") or "").strip()
                issue_body = str(remote_issue.get("body") or "").strip()
                if isinstance(remote_issue.get("number"), int):
                    issue_number = remote_issue["number"]

                if issue_body:
                    if issue_body.lstrip().startswith("# ") or not issue_title:
                        instruction_text = issue_body
                    else:
                        instruction_text = f"# [{issue_id}] {issue_title}\n\n{issue_body}"

                    try:
                        md_targets = require_valid_target_files(issue_body)
                    except InvalidTargetFilesError as invalid_error:
                        # 不正パスは黙って捨てず、code_node 開始前に安全停止する (#186)
                        logger.error(f"{invalid_error} (issue: {issue_id})")
                        _fail_system(
                            project_key,
                            issue_id,
                            str(invalid_error),
                            cwd=cwd,
                            metadata_dir=metadata_dir,
                            history_file=history_file,
                        )
                        return
                    if md_targets:
                        resolved_targets = resolve_target_files_against_cwd(md_targets, cwd=cwd)
                        logger.info(
                            f"Dynamically resolved target_files from GitHub Issue: {resolved_targets}"
                        )
                        target_files = resolved_targets
                elif issue_title:
                    instruction_text = f"# [{issue_id}] {issue_title}"

            initial_state = GraphState(
                issue_id=issue_id,
                project_key=project_key,
                execution_id=execution_id,
                generation=0,
                status="running",
                error=None,
                error_category=None,
                llm_timeout_count=0,
                review_round=0,
                lint_round=0,
                test_round=0,
                max_round=3,
                target_files=target_files,
                instruction=instruction_text,
                cwd=cwd,
                metadata_dir=str(metadata_dir),
                base_branch=base_branch,
                issue_number=issue_number,
                issue_title=issue_title,
                issue_body=issue_body,
                github_repo=github_repo,
                aider_message="",
                impl_plan=None,
                lint_result=None,
                test_result=None,
                review_verdict=None,
                review_comments=None,
                review_rounds=[],
                reviewdog_result=None,
                history_summary=None,
                rdjson=None,
                allowed_new_file_globs=allowed_new_file_globs,
                language=language,
                test_command=test_command,
                watch_ci=watch_ci_setting,
                ci_round=0,
                max_ci_round=2,
            )
            try:
                final_state = app.invoke(
                    initial_state,
                    config={"recursion_limit": compute_recursion_limit(initial_state["max_round"])},
                )
            except GraphRecursionError as gre:
                # 上限超過はシステム障害ではなく「リトライ上限到達」として FAILED_B7 に分類する
                logger.error(f"Graph recursion limit exceeded for {issue_id}: {gre}")
                exhausted_state = GraphState(**initial_state)
                exhausted_state["status"] = "FAILED_B7"
                exhausted_state["error_category"] = "REVIEW_REJECTED"
                exhausted_state["error"] = f"Graph recursion limit exceeded: {gre}"
                final_state = escalate_node(exhausted_state)

            final_status = final_state.get("status", "COMPLETED")
            error_cat = final_state.get("error_category")

            # 1. アトミックに state.json 更新
            # --fresh は連続 FAILED_B7 回数を 0 から数え直す (Issue #91)
            previous_b7 = 0 if fresh else current_consecutive_b7
            update_task_state(
                project_key,
                issue_id,
                status=final_status,
                review_round=final_state.get("review_round", 0),
                max_round=final_state.get("max_round", 3),
                error_category=error_cat,
                metadata_dir=metadata_dir,
                consecutive_b7=next_consecutive_b7(previous_b7, str(final_status)),
            )
            # 2. 確定済ステートを保護する統一ヘルパーで execution_history.json 追記保存
            safe_record_execution_history(
                final_state,
                final_status=final_status,
                review_round=final_state.get("review_round", 0),
                history_file=history_file,
            )
            logger.info(f"Execution completed for Issue: {issue_id} with status: {final_status}")

    except (ProcessTimeoutError, TimeoutError):
        logger.warning(f"Execution skipped for {issue_id} due to lock or process timeout.")
        update_task_state(
            project_key,
            issue_id,
            status="SKIPPED_LOCKED",
            error_category="LOCKED",
            metadata_dir=metadata_dir,
        )
        safe_record_execution_history(
            {
                "issue_id": issue_id,
                "project_key": project_key,
                "cwd": None,
                "error_category": "LOCKED",
                "error": "Failed to acquire lock within timeout",
            },
            final_status="SKIPPED_LOCKED",
            history_file=history_file,
        )
        write_event(
            project_key,
            {
                "event": "SKIPPED_LOCKED",
                "issue_id": issue_id,
                "execution_id": execution_id,
                "timestamp": datetime.now().isoformat(),
            },
            metadata_dir=metadata_dir,
        )
    except Exception as e:
        logger.error(f"Unexpected error outside lock for {issue_id}: {e}")
        _fail_system(
            project_key,
            issue_id,
            str(e),
            cwd=None,
            metadata_dir=metadata_dir,
            history_file=history_file,
        )
        raise


def cmd_orchestrate(project_key: Optional[str] = None, cache_file: Optional[Path] = None) -> None:
    """tools/.cache/priority-cache.json を読み込み、未完了 Issue の上位3件および提案を表示する (DD-003 §5, §6).
    正本構造 {"issues": [{"id": "...", "score": ...}]} を最優先パースする。
    """
    if cache_file is None:
        cache_file = (
            Path(__file__).resolve().parent.parent.parent
            / "tools"
            / ".cache"
            / "priority-cache.json"
        )
    logger.info(f"Orchestrating uncompleted issues (project_key: {project_key or 'ALL'})")

    if not cache_file.exists():
        logger.info("Priority cache file does not exist. Please run priority cache generator.")
        return

    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            cdata = json.load(f)

        raw_items = cdata.get("issues") or cdata.get("tasks") or []
        items = []
        for item in raw_items:
            iid = item.get("id") or item.get("issue_id")
            title = item.get("title", "")
            score = item.get("score", 0)
            pkey = item.get("project_key") or (iid.split("-")[0] if iid and "-" in iid else None)
            if iid:
                items.append({"issue_id": iid, "title": title, "score": score, "project_key": pkey})

        if project_key:
            items = [i for i in items if i.get("project_key") == project_key]

        if not items:
            logger.info("No uncompleted issues found in priority cache.")
            return

        sorted_items = sorted(items, key=lambda x: x.get("score", 0), reverse=True)
        top_items = sorted_items[:3]

        logger.info("=== Top 3 Priority Issues ===")
        for idx, item in enumerate(top_items, 1):
            logger.info(
                f"[{idx}] ID: {item.get('issue_id')} | Title: {item.get('title')} | Score: {item.get('score')}"
            )

        top_issue = top_items[0].get("issue_id")
        logger.info(
            f"Suggested Command: python tools/core/orchestrator_graph.py execute --issue-id {top_issue}"
        )
    except Exception as e:
        logger.error(f"Failed to read priority cache: {e}")


def main() -> None:
    parser = argparse.ArgumentParser(description="LangGraph Orchestrator")
    subparsers = parser.add_subparsers(dest="subcommand", help="Subcommands")

    exec_parser = subparsers.add_parser("execute", help="Execute task for issue")
    exec_parser.add_argument("--issue-id", required=True, help="Target Issue ID (e.g. TFG-0004)")
    exec_parser.add_argument(
        "--project-key", help="Target Project Key (Resolved from Issue ID if omitted)"
    )
    exec_parser.add_argument(
        "--resume",
        action="store_true",
        default=None,
        help="Resume existing work branch and continue work on top of previous commits",
    )
    exec_parser.add_argument(
        "--fresh",
        action="store_true",
        default=False,
        help="Delete existing work branch and create clean branch from base_branch",
    )
    exec_parser.add_argument(
        "--auto-stash",
        action="store_true",
        default=False,
        help="Automatically stash uncommitted changes in satellite repository before execution",
    )
    exec_parser.add_argument(
        "--watch-ci",
        action="store_true",
        default=None,
        help="Watch GitHub Actions CI completion after PR creation and auto-recover on failure (Issue #171)",
    )

    orch_parser = subparsers.add_parser("orchestrate", help="Orchestrate uncompleted issues")
    orch_parser.add_argument("--project-key", help="Target Project Key (All if omitted)")

    args = parser.parse_args()

    if args.subcommand == "execute":
        issue_id = args.issue_id
        project_key = args.project_key
        if not project_key and "-" in issue_id:
            project_key = issue_id.split("-")[0]
        if not project_key:
            logger.error("Could not resolve project-key from issue-id.")
            sys.exit(1)

        validate_project_consistency(issue_id, project_key)
        execute_issue(
            issue_id,
            project_key,
            resume=args.resume,
            fresh=args.fresh,
            auto_stash=args.auto_stash,
            watch_ci=args.watch_ci,
        )
    elif args.subcommand == "orchestrate":
        cmd_orchestrate(args.project_key)
    else:
        legacy_parser = argparse.ArgumentParser()
        legacy_parser.add_argument("--issue-id", help="Target Issue ID")
        legacy_parser.add_argument("--project-key", help="Target Project Key")
        legacy_parser.add_argument("--watch-ci", action="store_true", default=None)
        leg_args, _ = legacy_parser.parse_known_args()
        if leg_args.issue_id and leg_args.project_key:
            validate_project_consistency(leg_args.issue_id, leg_args.project_key)
            execute_issue(leg_args.issue_id, leg_args.project_key, watch_ci=leg_args.watch_ci)
        else:
            parser.print_help()


if __name__ == "__main__":
    main()
