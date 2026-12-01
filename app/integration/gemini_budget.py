"""Gemini OCR 전용 로컬 호출 예산·원장 가드.

Google Vision 원장(`eval/_local/google_vision/call_budget.jsonl`)과 **완전히 분리**된
`eval/_local/gemini_ocr/` 아래에서만 동작한다.

안전 원칙은 Google Vision 가드와 같다.
- API 호출 **전에** 잠금 안에서 슬롯을 예약하고 ``flush`` + ``fsync`` 한다.
- 정책이 확인되지 않았거나 원장이 손상됐으면 fail-closed.
- 자동 재시도는 하지 않는다. 모든 시도가 슬롯 1회를 소비한다.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.integration.google_vision_budget import (
    BudgetError,
    BudgetExceeded,
    BudgetUnverified,
    FileLock,
    _outcomes_by_call,
    _parse_entries,
    _reservations,
    utc_month,
    utc_timestamp,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GEMINI_DIR = PROJECT_ROOT / "eval" / "_local" / "gemini_ocr"
BUDGET_LEDGER_PATH = GEMINI_DIR / "call_budget.jsonl"
LOCK_PATH = GEMINI_DIR / "call_budget.lock"

#: 명시값이 없을 때 쓰는 프로젝트 전체 누적 상한. 월별 상한은 항상 명시한다.
DEFAULT_CUMULATIVE_CALL_CAP = 200

ENV_QUOTA_CONFIRMED = "AI1_GEMINI_QUOTA_CONFIRMED"
ENV_MONTHLY_CALL_CAP = "AI1_GEMINI_MONTHLY_CALL_CAP"
ENV_CUMULATIVE_CALL_CAP = "AI1_GEMINI_CUMULATIVE_CALL_CAP"

_TRUTHY = {"1", "true", "yes", "on"}
_POSITIVE_INT = re.compile(r"^[1-9][0-9]*$")


def _is_truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in _TRUTHY


def _positive_int(raw: str | None, name: str) -> int:
    text = (raw or "").strip()
    if not _POSITIVE_INT.match(text):
        raise BudgetUnverified(f"{name} 는 1 이상의 정수여야 한다.")
    return int(text)


@dataclass(frozen=True)
class GeminiQuotaPolicy:
    """Gemini OCR 호출 상한. 값은 코드에 하드코딩하지 않고 환경변수로 받는다."""

    monthly_call_cap: int
    cumulative_call_cap: int

    def __post_init__(self) -> None:
        if not isinstance(self.monthly_call_cap, int) or self.monthly_call_cap <= 0:
            raise BudgetUnverified(f"{ENV_MONTHLY_CALL_CAP} 는 1 이상의 정수여야 한다.")
        if not isinstance(self.cumulative_call_cap, int) or self.cumulative_call_cap <= 0:
            raise BudgetUnverified(f"{ENV_CUMULATIVE_CALL_CAP} 는 1 이상의 정수여야 한다.")

    @classmethod
    def from_environment(cls, env=None) -> "GeminiQuotaPolicy":
        env = os.environ if env is None else env
        if not _is_truthy(env.get(ENV_QUOTA_CONFIRMED)):
            raise BudgetUnverified(
                f"{ENV_QUOTA_CONFIRMED} 미확인 — Gemini OCR 예산 정책이 확인되지 않아 "
                "호출을 허용하지 않는다."
            )
        monthly = _positive_int(env.get(ENV_MONTHLY_CALL_CAP), ENV_MONTHLY_CALL_CAP)
        raw_cumulative = env.get(ENV_CUMULATIVE_CALL_CAP)
        if raw_cumulative is None or not raw_cumulative.strip():
            cumulative = DEFAULT_CUMULATIVE_CALL_CAP
        else:
            cumulative = _positive_int(raw_cumulative, ENV_CUMULATIVE_CALL_CAP)
        return cls(monthly_call_cap=monthly, cumulative_call_cap=cumulative)

    def to_dict(self) -> dict:
        return {
            "monthly_call_cap": self.monthly_call_cap,
            "cumulative_call_cap": self.cumulative_call_cap,
        }


def status(
    ledger_path: Path = BUDGET_LEDGER_PATH,
    *,
    policy: GeminiQuotaPolicy | None = None,
    now: float | datetime | None = None,
) -> dict:
    """읽기 전용 원장 상태. 비밀값은 담지 않는다."""
    entries = _parse_entries(ledger_path)
    reservations = _reservations(entries)
    outcomes = _outcomes_by_call(entries)
    month = utc_month(now)
    monthly = [entry for entry in reservations if entry.get("reserved_at", "")[:7] == month]

    succeeded = failed = unknown = 0
    for entry in monthly:
        outcome = outcomes.get(entry.get("call_id"))
        if outcome is None:
            unknown += 1
        elif outcome.get("status") == "succeeded":
            succeeded += 1
        elif outcome.get("status") == "failed":
            failed += 1
        else:
            unknown += 1

    cumulative_used = len(reservations)
    monthly_cap = policy.monthly_call_cap if policy else None
    cumulative_cap = policy.cumulative_call_cap if policy else None
    blocked_reason = None
    if policy is None:
        blocked_reason = "quota_unverified"
    elif monthly_cap is not None and len(monthly) >= monthly_cap:
        blocked_reason = "monthly_cap_reached"
    elif cumulative_cap is not None and cumulative_used >= cumulative_cap:
        blocked_reason = "cumulative_cap_reached"

    return {
        "month": month,
        "monthly_reserved": len(monthly),
        "monthly_succeeded": succeeded,
        "monthly_failed": failed,
        "monthly_unknown": unknown,
        "monthly_cap": monthly_cap,
        "monthly_remaining": (
            max(0, monthly_cap - len(monthly)) if monthly_cap is not None else None
        ),
        "cumulative_used": cumulative_used,
        "cumulative_cap": cumulative_cap,
        "cumulative_remaining": (
            max(0, cumulative_cap - cumulative_used) if cumulative_cap is not None else None
        ),
        "blocked": blocked_reason is not None,
        "blocked_reason": blocked_reason,
        "ledger_path": str(ledger_path),
    }


def check_budget(
    planned: int,
    *,
    policy: GeminiQuotaPolicy | None = None,
    ledger_path: Path = BUDGET_LEDGER_PATH,
    now: float | datetime | None = None,
) -> dict:
    """실행 전 누적·월별 상한을 함께 확인한다."""
    resolved = policy or GeminiQuotaPolicy.from_environment()
    entries = _parse_entries(ledger_path)
    reservations = _reservations(entries)
    month = utc_month(now)
    monthly_used = sum(1 for entry in reservations if entry.get("reserved_at", "")[:7] == month)
    cumulative_used = len(reservations)
    if cumulative_used + planned > resolved.cumulative_call_cap:
        raise BudgetExceeded(
            "Gemini OCR 누적 상한을 넘는다 — 이미 {}회, 이번 계획 {}회, 상한 {}회."
            .format(cumulative_used, planned, resolved.cumulative_call_cap)
        )
    if monthly_used + planned > resolved.monthly_call_cap:
        raise BudgetExceeded(
            "Gemini OCR 월 상한을 넘는다 — 이번 달 {}회, 이번 계획 {}회, 상한 {}회."
            .format(monthly_used, planned, resolved.monthly_call_cap)
        )
    return {
        "month": month,
        "monthly_used": monthly_used,
        "cumulative_used": cumulative_used,
    }


def reserve_call_slot(
    run_id: str,
    image_id: str,
    *,
    policy: GeminiQuotaPolicy | None = None,
    ledger_path: Path = BUDGET_LEDGER_PATH,
    lock_path: Path = LOCK_PATH,
    call_id: str | None = None,
    now: float | datetime | None = None,
) -> int:
    """Gemini 요청 전에 슬롯을 원자적으로 예약한다."""
    resolved = policy or GeminiQuotaPolicy.from_environment()
    call_id = call_id or uuid.uuid4().hex
    month = utc_month(now)
    stamp = utc_timestamp(now)
    ledger = Path(ledger_path)

    with FileLock(Path(lock_path)):
        entries = _parse_entries(ledger)
        reservations = _reservations(entries)
        cumulative_used = len(reservations)
        monthly_used = sum(
            1 for entry in reservations if entry.get("reserved_at", "")[:7] == month
        )
        if cumulative_used + 1 > resolved.cumulative_call_cap:
            raise BudgetExceeded(
                "Gemini OCR 누적 상한 도달 — 이미 {}회, 상한 {}회."
                .format(cumulative_used, resolved.cumulative_call_cap)
            )
        if monthly_used + 1 > resolved.monthly_call_cap:
            raise BudgetExceeded(
                "Gemini OCR 월 상한 도달 — 이번 달 {}회, 상한 {}회."
                .format(monthly_used, resolved.monthly_call_cap)
            )

        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "kind": "reservation",
                        "provider": "gemini",
                        "run_id": run_id,
                        "call_id": call_id,
                        "id": image_id,
                        "reserved_at": stamp,
                        "month": month,
                        "status": "reserved",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        return cumulative_used + 1


def record_outcome(
    call_id: str,
    outcome: str,
    *,
    reason: str | None = None,
    ledger_path: Path = BUDGET_LEDGER_PATH,
    lock_path: Path = LOCK_PATH,
    now: float | datetime | None = None,
) -> None:
    """호출 결과를 원장에 남긴다. 예약 차감은 이미 끝났다."""
    if outcome not in ("succeeded", "failed"):
        raise BudgetError("outcome 은 succeeded/failed 중 하나여야 한다.")
    ledger = Path(ledger_path)
    with FileLock(Path(lock_path)):
        _parse_entries(ledger)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "kind": "outcome",
                        "provider": "gemini",
                        "call_id": call_id,
                        "recorded_at": utc_timestamp(now),
                        "month": utc_month(now),
                        "status": outcome,
                        "reason": reason,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
