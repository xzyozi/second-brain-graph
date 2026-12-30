"""tests/test_agy_usage.py - agy usage --json 取得・解析・事前ゲートの単体テスト (Issue #154, #157, #158)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tools.backends.agy_client import AgyExitError, AgyTimeoutError
from tools.backends.agy_usage import (
    check_agy_usage_gate,
    evaluate_usage_gate,
    fetch_agy_usage,
    parse_agy_usage_json,
)

FAKE_AGY_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "fake_agy.py"


def _make_usage_payload(
    *,
    gemini_weekly: float = 0.93,
    gemini_5h: float = 0.89,
    third_party_weekly: float = 1.0,
    third_party_5h: float = 1.0,
    include_3p_reset: bool = False,
) -> str:
    tp_weekly: dict[str, object] = {
        "id": "3p-weekly",
        "name": "Weekly Limit Remaining",
        "window": "weekly",
        "remaining_fraction": third_party_weekly,
    }
    tp_5h: dict[str, object] = {
        "id": "3p-5h",
        "name": "Five Hour Limit Remaining",
        "window": "5h",
        "remaining_fraction": third_party_5h,
    }
    if include_3p_reset:
        tp_weekly["reset_time"] = "2027-01-04T00:00:00Z"
        tp_5h["reset_time"] = "2026-12-31T00:00:00Z"

    return json.dumps(
        {
            "conversation_id": "",
            "status": "SUCCESS",
            "duration_seconds": 0,
            "num_turns": 0,
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": 0,
            },
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": gemini_weekly,
                                    "reset_time": "2027-01-03T09:03:25Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": gemini_5h,
                                    "reset_time": "2026-12-30T15:49:36Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [tp_weekly, tp_5h],
                        },
                    ]
                },
            },
        }
    )


def _create_fake_agy_wrapper(tmp_path: Path) -> Path:
    if sys.platform.startswith("win"):
        wrapper = tmp_path / "fake_agy_wrapper.cmd"
        wrapper.write_text(
            f'@echo off\n"{sys.executable}" "{FAKE_AGY_SCRIPT}" %*\n', encoding="utf-8"
        )
        return wrapper
    wrapper = tmp_path / "fake_agy_wrapper.sh"
    wrapper.write_text(
        f'#!/usr/bin/env bash\nexec "{sys.executable}" "{FAKE_AGY_SCRIPT}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    return wrapper


def test_parse_agy_usage_json_handles_missing_reset_time() -> None:
    report = parse_agy_usage_json(_make_usage_payload())
    assert report.status == "SUCCESS"
    assert len(report.groups) == 2

    gemini = report.groups[0]
    assert gemini.name == "Gemini Models"
    assert gemini.buckets[0].remaining_fraction == pytest.approx(0.93)
    assert gemini.buckets[0].reset_time == "2027-01-03T09:03:25Z"

    third_party = report.groups[1]
    assert third_party.name == "Claude and GPT models"
    assert third_party.buckets[0].remaining_fraction == pytest.approx(1.0)
    assert third_party.buckets[0].reset_time is None


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"status": "ERROR", "command": {"name": "usage", "data": {"groups": []}}}),
        json.dumps({"status": "SUCCESS", "command": {"name": "other", "data": {"groups": []}}}),
        json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}),
        json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {"id": "b1", "window": "5h", "remaining_fraction": 1.5}
                                ],
                            }
                        ]
                    },
                },
            }
        ),
    ],
)
def test_parse_agy_usage_json_rejects_invalid_payloads(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_agy_usage_json(raw)


def test_evaluate_usage_gate_thresholds_and_group_filter() -> None:
    report_ok = parse_agy_usage_json(_make_usage_payload(gemini_weekly=0.10, gemini_5h=0.10))
    decision_ok = evaluate_usage_gate(
        report_ok, min_remaining_fraction=0.10, target_groups=["Gemini Models"]
    )
    assert decision_ok.allowed is True
    assert decision_ok.bypassed is False

    report_low = parse_agy_usage_json(_make_usage_payload(gemini_weekly=0.90, gemini_5h=0.05))
    decision_low = evaluate_usage_gate(
        report_low, min_remaining_fraction=0.10, target_groups=["Gemini Models"]
    )
    assert decision_low.allowed is False
    assert decision_low.bypassed is False
    assert [b.id for b in decision_low.blocked_buckets] == ["gemini-5h"]
    assert "5.0%" in decision_low.reason

    # 対象外グループが枯渇していても Gemini Models だけ見ている場合は許可
    report_other_low = parse_agy_usage_json(
        _make_usage_payload(gemini_weekly=0.90, gemini_5h=0.90, third_party_weekly=0.01)
    )
    assert (
        evaluate_usage_gate(
            report_other_low, min_remaining_fraction=0.10, target_groups=["Gemini Models"]
        ).allowed
        is True
    )
    # 全グループ対象ならブロック
    assert (
        evaluate_usage_gate(
            report_other_low, min_remaining_fraction=0.10, target_groups=None
        ).allowed
        is False
    )

    # 未知グループ名のみ指定時は fail-open バイパス
    decision_missing = evaluate_usage_gate(
        report_ok, min_remaining_fraction=0.10, target_groups=["Unknown Group"]
    )
    assert decision_missing.allowed is True
    assert decision_missing.bypassed is True


def test_fetch_and_gate_with_fake_agy_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = _create_fake_agy_wrapper(tmp_path)
    monkeypatch.setenv("SBOS_AGY_EXECUTABLE", str(wrapper))

    # 正常系
    monkeypatch.setenv("FAKE_AGY_USAGE_MODE", "ok")
    report = fetch_agy_usage(timeout=10)
    assert report.groups[0].name == "Gemini Models"
    assert check_agy_usage_gate(target_groups=["Gemini Models"], timeout=10).allowed is True

    # 閾値未満
    monkeypatch.setenv("FAKE_AGY_USAGE_JSON", _make_usage_payload(gemini_weekly=0.05))
    blocked = check_agy_usage_gate(
        min_remaining_fraction=0.10, target_groups=["Gemini Models"], timeout=10
    )
    assert blocked.allowed is False
    assert blocked.bypassed is False

    # JSON 不正 -> check_agy_usage_gate は fail-open
    monkeypatch.delenv("FAKE_AGY_USAGE_JSON", raising=False)
    monkeypatch.setenv("FAKE_AGY_USAGE_MODE", "invalid_json")
    bypassed_json = check_agy_usage_gate(timeout=10)
    assert bypassed_json.allowed is True
    assert bypassed_json.bypassed is True

    # 非0終了 -> fetch は AgyExitError、gate は fail-open
    monkeypatch.setenv("FAKE_AGY_USAGE_MODE", "exit")
    monkeypatch.setenv("FAKE_AGY_USAGE_STDERR", "rate limit exceeded")
    with pytest.raises(AgyExitError):
        fetch_agy_usage(timeout=10)
    bypassed_exit = check_agy_usage_gate(timeout=10)
    assert bypassed_exit.allowed is True
    assert bypassed_exit.bypassed is True

    # タイムアウト -> fetch は AgyTimeoutError、gate は fail-open
    monkeypatch.setenv("FAKE_AGY_USAGE_MODE", "timeout")
    monkeypatch.setenv("FAKE_AGY_USAGE_SLEEP", "2.0")
    with pytest.raises(AgyTimeoutError):
        fetch_agy_usage(timeout=1)
    bypassed_timeout = check_agy_usage_gate(timeout=1)
    assert bypassed_timeout.allowed is True
    assert bypassed_timeout.bypassed is True
