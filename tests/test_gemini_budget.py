"""Gemini OCR 전용 예산·원장 가드 테스트 (외부 호출 없음)."""
from __future__ import annotations

import json

import pytest

from app.integration import gemini_budget
from app.integration.google_vision_budget import (
    BudgetExceeded,
    BudgetLedgerCorrupt,
    BudgetUnverified,
)


def _policy(monthly=2, cumulative=3):
    return gemini_budget.GeminiQuotaPolicy(
        monthly_call_cap=monthly, cumulative_call_cap=cumulative
    )


def _env(**overrides):
    env = {
        "AI1_GEMINI_QUOTA_CONFIRMED": "1",
        "AI1_GEMINI_MONTHLY_CALL_CAP": "2",
        "AI1_GEMINI_CUMULATIVE_CALL_CAP": "3",
    }
    env.update(overrides)
    return env


def test_policy_from_environment_reads_caps():
    policy = gemini_budget.GeminiQuotaPolicy.from_environment(_env())
    assert policy.monthly_call_cap == 2
    assert policy.cumulative_call_cap == 3
    assert policy.to_dict() == {"monthly_call_cap": 2, "cumulative_call_cap": 3}


def test_policy_defaults_cumulative_when_unset():
    env = _env()
    env.pop("AI1_GEMINI_CUMULATIVE_CALL_CAP")
    policy = gemini_budget.GeminiQuotaPolicy.from_environment(env)
    assert policy.cumulative_call_cap == gemini_budget.DEFAULT_CUMULATIVE_CALL_CAP


def test_policy_requires_confirmation():
    with pytest.raises(BudgetUnverified):
        gemini_budget.GeminiQuotaPolicy.from_environment(
            _env(AI1_GEMINI_QUOTA_CONFIRMED="0")
        )


@pytest.mark.parametrize("bad", ["", "0", "-1", "abc"])
def test_policy_rejects_invalid_monthly_cap(bad):
    with pytest.raises(BudgetUnverified):
        gemini_budget.GeminiQuotaPolicy.from_environment(
            _env(AI1_GEMINI_MONTHLY_CALL_CAP=bad)
        )


@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_policy_rejects_invalid_cumulative_cap(bad):
    with pytest.raises(BudgetUnverified):
        gemini_budget.GeminiQuotaPolicy.from_environment(
            _env(AI1_GEMINI_CUMULATIVE_CALL_CAP=bad)
        )


def test_reserve_record_and_status(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    lock = tmp_path / "call_budget.lock"
    policy = _policy(monthly=2, cumulative=3)

    gemini_budget.reserve_call_slot(
        "run", "img1", policy=policy, ledger_path=ledger, lock_path=lock, call_id="c1"
    )
    gemini_budget.record_outcome(
        "c1", "succeeded", ledger_path=ledger, lock_path=lock
    )
    report = gemini_budget.status(ledger, policy=policy)
    assert report["monthly_reserved"] == 1
    assert report["monthly_succeeded"] == 1
    assert report["cumulative_used"] == 1
    assert report["cumulative_remaining"] == 2
    assert report["blocked"] is False


def test_monthly_cap_is_enforced(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    lock = tmp_path / "call_budget.lock"
    policy = _policy(monthly=1, cumulative=3)
    gemini_budget.reserve_call_slot(
        "run", "img1", policy=policy, ledger_path=ledger, lock_path=lock, call_id="c1"
    )
    with pytest.raises(BudgetExceeded):
        gemini_budget.reserve_call_slot(
            "run", "img2", policy=policy, ledger_path=ledger, lock_path=lock, call_id="c2"
        )


def test_cumulative_cap_is_enforced(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    lock = tmp_path / "call_budget.lock"
    policy = _policy(monthly=10, cumulative=1)
    gemini_budget.reserve_call_slot(
        "run", "img1", policy=policy, ledger_path=ledger, lock_path=lock, call_id="c1"
    )
    with pytest.raises(BudgetExceeded):
        gemini_budget.reserve_call_slot(
            "run", "img2", policy=policy, ledger_path=ledger, lock_path=lock, call_id="c2"
        )


def test_corrupt_ledger_fails_closed(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    lock = tmp_path / "call_budget.lock"
    ledger.write_text("not-json\n", encoding="utf-8")
    with pytest.raises(BudgetLedgerCorrupt):
        gemini_budget.reserve_call_slot(
            "run", "img1", policy=_policy(), ledger_path=ledger, lock_path=lock
        )


def test_outcome_is_written_with_provider(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    lock = tmp_path / "call_budget.lock"
    gemini_budget.reserve_call_slot(
        "run", "img1", policy=_policy(), ledger_path=ledger, lock_path=lock, call_id="c1"
    )
    gemini_budget.record_outcome(
        "c1", "failed", reason="Timeout", ledger_path=ledger, lock_path=lock
    )
    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["provider"] == "gemini"
    assert lines[0]["kind"] == "reservation"
    assert lines[1]["provider"] == "gemini"
    assert lines[1]["kind"] == "outcome"
    assert lines[1]["status"] == "failed"
    assert lines[1]["reason"] == "Timeout"


def test_status_marks_unverified_without_policy(tmp_path):
    ledger = tmp_path / "call_budget.jsonl"
    ledger.write_text("", encoding="utf-8")
    report = gemini_budget.status(ledger)
    assert report["blocked"] is True
    assert report["blocked_reason"] == "quota_unverified"
    assert report["monthly_cap"] is None
