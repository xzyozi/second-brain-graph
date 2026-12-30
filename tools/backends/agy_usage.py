"""agy (Antigravity CLI) のクォータ残量取得・事前ゲート判定モジュール (Issue #154, #157).

`agy usage --json` を非対話で実行し、モデルグループ別の 5時間枠 / 週次枠の
残量 (`remaining_fraction`) とリセット時刻 (`reset_time`, 100%時は省略) を検証する。
取得失敗・タイムアウト・未導入・形式変更時は fail-open (警告して実行継続) を維持する。
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Optional

from tools.backends.agy_client import (
    AgyTimeoutError,
    _terminate_process_tree,
    classify_agy_exit,
    resolve_agy_executable,
)

logger = logging.getLogger("agy_usage")

DEFAULT_MIN_REMAINING_FRACTION = 0.10
DEFAULT_USAGE_TIMEOUT_SECONDS = 30
CHECKED_WINDOWS = frozenset({"5h", "weekly"})


@dataclass(frozen=True)
class UsageBucket:
    """モデルグループ内の単一クォータ枠 (5h / weekly)."""

    id: str
    window: str
    remaining_fraction: float
    reset_time: Optional[str] = None


@dataclass(frozen=True)
class UsageGroup:
    """モデルグループ単位のクォータ情報."""

    name: str
    buckets: tuple[UsageBucket, ...]


@dataclass(frozen=True)
class AgyUsageReport:
    """`agy usage --json` の正規化レポート DTO."""

    status: str
    groups: tuple[UsageGroup, ...]


@dataclass(frozen=True)
class UsageGateDecision:
    """Issue 開始前の usage gate 判定結果."""

    allowed: bool
    bypassed: bool
    reason: str
    report: Optional[AgyUsageReport] = None
    blocked_buckets: tuple[UsageBucket, ...] = ()


def parse_agy_usage_json(raw_output: str) -> AgyUsageReport:
    """`agy usage --json` の出力文字列を AgyUsageReport へ変換する.

    `remaining_fraction == 1` のバケットでは `reset_time` キー自体が省略される
    (agy 1.6.5 実測) ため、Optional として扱う。
    """
    if not raw_output or not raw_output.strip():
        raise ValueError("agy usage JSON output is empty")

    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as e:
        raise ValueError(f"Failed to parse agy usage JSON: {e}") from e

    if not isinstance(data, dict):
        raise ValueError("agy usage JSON root must be an object")

    status = data.get("status")
    if status != "SUCCESS":
        raise ValueError(f"agy usage status is not SUCCESS: {status!r}")

    command = data.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("agy usage JSON missing command.name == 'usage'")

    cmd_data = command.get("data")
    if not isinstance(cmd_data, dict):
        raise ValueError("agy usage JSON missing command.data object")

    raw_groups = cmd_data.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        raise ValueError("agy usage JSON command.data.groups must be a non-empty list")

    groups: list[UsageGroup] = []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            raise ValueError("agy usage group entry must be an object")
        name = raw_group.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("agy usage group missing non-empty name")
        raw_buckets = raw_group.get("buckets")
        if not isinstance(raw_buckets, list):
            raise ValueError(f"agy usage group '{name}' buckets must be a list")

        buckets: list[UsageBucket] = []
        for raw_bucket in raw_buckets:
            if not isinstance(raw_bucket, dict):
                raise ValueError(f"agy usage bucket in '{name}' must be an object")
            bucket_id = raw_bucket.get("id")
            window = raw_bucket.get("window")
            remaining = raw_bucket.get("remaining_fraction")
            reset_time = raw_bucket.get("reset_time")

            if not isinstance(bucket_id, str) or not bucket_id.strip():
                raise ValueError(f"agy usage bucket in '{name}' missing non-empty id")
            if not isinstance(window, str) or not window.strip():
                raise ValueError(f"agy usage bucket '{bucket_id}' missing non-empty window")
            if (
                isinstance(remaining, bool)
                or not isinstance(remaining, (int, float))
                or not (0.0 <= float(remaining) <= 1.0)
            ):
                raise ValueError(
                    f"agy usage bucket '{bucket_id}' has invalid remaining_fraction: {remaining!r}"
                )
            if reset_time is not None and not isinstance(reset_time, str):
                raise ValueError(
                    f"agy usage bucket '{bucket_id}' has invalid reset_time: {reset_time!r}"
                )

            buckets.append(
                UsageBucket(
                    id=bucket_id,
                    window=window,
                    remaining_fraction=float(remaining),
                    reset_time=reset_time,
                )
            )
        groups.append(UsageGroup(name=name, buckets=tuple(buckets)))

    return AgyUsageReport(status=status, groups=tuple(groups))


def fetch_agy_usage(
    *,
    timeout: int = DEFAULT_USAGE_TIMEOUT_SECONDS,
    cwd: Optional[str] = None,
) -> AgyUsageReport:
    """`agy usage --json` を実行して正規化済みレポートを返す."""
    agy_exe = resolve_agy_executable()
    cmd = [agy_exe, "usage", "--json"]

    popen_kwargs: dict[str, Any] = {}
    if not sys.platform.startswith("win"):
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_kwargs,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        proc.wait()
        raise AgyTimeoutError(f"agy usage timed out after {timeout} seconds") from None

    if proc.returncode != 0:
        output = "\n".join(part for part in (stdout, stderr) if part)
        err_msg = f"agy usage failed with returncode {proc.returncode}: {output[:500]}"
        raise classify_agy_exit(err_msg, returncode=proc.returncode)

    return parse_agy_usage_json(stdout or "")


def evaluate_usage_gate(
    report: AgyUsageReport,
    *,
    min_remaining_fraction: float = DEFAULT_MIN_REMAINING_FRACTION,
    target_groups: Optional[list[str]] = None,
) -> UsageGateDecision:
    """レポートの 5h / weekly 残量を閾値と比較し、実行可否を返す."""
    if not (0.0 <= min_remaining_fraction <= 1.0):
        raise ValueError(
            f"min_remaining_fraction must be between 0.0 and 1.0, got {min_remaining_fraction}"
        )

    if target_groups:
        normalized_targets = {g.strip().lower() for g in target_groups if g.strip()}
        matched_groups = [g for g in report.groups if g.name.strip().lower() in normalized_targets]
        if not matched_groups:
            return UsageGateDecision(
                allowed=True,
                bypassed=True,
                reason=f"No matching agy usage group found for {sorted(normalized_targets)} (bypassed)",
                report=report,
            )
    else:
        matched_groups = list(report.groups)

    blocked: list[UsageBucket] = []
    for group in matched_groups:
        for bucket in group.buckets:
            if (
                bucket.window in CHECKED_WINDOWS
                and bucket.remaining_fraction < min_remaining_fraction
            ):
                blocked.append(bucket)

    if blocked:
        details = ", ".join(
            f"{b.id}={b.remaining_fraction * 100:.1f}%"
            + (f" (reset={b.reset_time})" if b.reset_time else "")
            for b in blocked
        )
        return UsageGateDecision(
            allowed=False,
            bypassed=False,
            reason=(f"agy quota below threshold ({min_remaining_fraction * 100:.1f}%): {details}"),
            report=report,
            blocked_buckets=tuple(blocked),
        )

    return UsageGateDecision(
        allowed=True,
        bypassed=False,
        reason=f"agy quota OK (threshold >= {min_remaining_fraction * 100:.1f}%)",
        report=report,
    )


def check_agy_usage_gate(
    *,
    min_remaining_fraction: float = DEFAULT_MIN_REMAINING_FRACTION,
    target_groups: Optional[list[str]] = None,
    timeout: int = DEFAULT_USAGE_TIMEOUT_SECONDS,
    cwd: Optional[str] = None,
) -> UsageGateDecision:
    """usage 取得と閾値判定を行う fail-open ゲート関数."""
    try:
        report = fetch_agy_usage(timeout=timeout, cwd=cwd)
        return evaluate_usage_gate(
            report,
            min_remaining_fraction=min_remaining_fraction,
            target_groups=target_groups,
        )
    except Exception as e:
        logger.warning(f"agy usage gate bypassed due to error (fail-open): {e}")
        return UsageGateDecision(
            allowed=True,
            bypassed=True,
            reason=f"agy usage unavailable (fail-open): {e}",
        )
