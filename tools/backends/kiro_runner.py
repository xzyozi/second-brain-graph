"""kiro-cli によるコード編集実行の薄いランナー.

CoderRunError は agy_runner と共通の基底例外を再利用し、KiroRunError はそのサブクラスとする。
"""

import logging
from typing import List, Optional

from tools.backends.agy_policy import AgyPolicyDeniedError
from tools.backends.agy_runner import CoderRunError
from tools.backends.kiro_client import (
    KiroError,
    KiroExitError,
    KiroNotFoundError,
    KiroTimeoutError,
    run_kiro_in_workdir,
)
from tools.core.edit_guard import (
    MotherRepositoryProtectionError,
    cleanup_unauthorized_aider_artifacts,
    prepare_guard,
)

logger = logging.getLogger("kiro_runner")


class KiroRunError(CoderRunError):
    """kiro-cli 実行時のエラー."""

    pass


def run_kiro_edit(
    instruction: str,
    target_files: List[str],
    cwd: Optional[str],
    *,
    timeout: int = 1200,
    allowed_new_file_globs: Optional[List[str]] = None,
    project_key: Optional[str] = None,
    model: Optional[str] = None,
) -> bool:
    """kiro-cli にコード編集を行わせる.

    - cwd は必須 (衛星ワークツリー)。母艦でないことの検証は呼び出し側の責務とする。
    - 成功・失敗にかかわらず、target_files 外の変更は cleanup_unauthorized_aider_artifacts で
      後始末する。
    - タイムアウトのメッセージには 'timed out' を含む (KiroTimeoutError のメッセージをそのまま使う)。
    """
    if not cwd:
        raise KiroRunError("run_kiro_edit requires a non-empty cwd")

    try:
        prepare_guard(
            cwd,
            target_files,
            allowed_new_file_globs=allowed_new_file_globs,
        )
    except MotherRepositoryProtectionError as e:
        raise KiroRunError(f"Security violation: {e}") from e

    policy_denied = False
    try:
        try:
            run_kiro_in_workdir(
                instruction,
                cwd=cwd,
                timeout=timeout,
                project_key=project_key,
                model=model,
            )
        except AgyPolicyDeniedError as e:
            policy_denied = True
            raise KiroRunError(str(e)) from e
        return True
    except KiroTimeoutError as e:
        raise KiroRunError(str(e)) from e
    except KiroNotFoundError as e:
        raise KiroRunError(f"kiro is not available: {e}") from e
    except KiroExitError as e:
        raise KiroRunError(str(e)) from e
    except KiroError as e:
        raise KiroRunError(str(e)) from e
    finally:
        if policy_denied:
            handled = []
        elif allowed_new_file_globs is not None:
            handled = cleanup_unauthorized_aider_artifacts(
                cwd, target_files, allowed_new_file_globs=allowed_new_file_globs
            )
        else:
            handled = cleanup_unauthorized_aider_artifacts(cwd, target_files)
        if handled:
            logger.warning(f"[kiro_runner] Reverted/removed files outside target_files: {handled}")
