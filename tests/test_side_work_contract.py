"""곁계산(side_work) 계약 회귀 — docs/AI1_곁계산_계약초안_2026-11-25.md §4.

경로: POST /api/v1/attempts/{attempt_id}/analyze

검증:
  - main + side_work 혼합 입력 → 200, 전체 목록 기준 step_no/step_role
  - 곁계산은 valid=null / status=unreviewable / is_correct=null, 오류·관측 없음
  - 곁계산이 오류로 판정될 내용이어도 주 흐름의 연쇄를 깨지 않는다
  - legacy solution_text 입력은 step_role='unknown' 이고 기존 동작 그대로
  - 422 E_BAD_SOLUTION_INPUT (missing/conflicting/invalid_role/no_main_step)
  - 단계 수 상한 (main 30 / side_work 30)
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.pipeline.analyzer import reset_knowledge
from app.pipeline.repository import reset_repository

client = TestClient(app)
URL = "/api/v1/attempts/{attempt_id}/analyze"

PROBLEM = "3x^2+2x=0"
SKILLS = ["quadratic_equation"]

# 정답 풀이는 곁계산 없이 주 흐름만 갖는다 (정렬 기준).
SOLUTION = {
    "solution_id": "SOL-SIDE-1",
    "steps": [
        {"latex_text": "3x^2+2x=0"},
        {"latex_text": "x(3x+2)=0"},
    ],
    "answer_latex": "x=0, x=-2/3",
}


def steps(*items: tuple[str, str]) -> list[dict]:
    """(text, role) 목록 → 요청 항목."""
    return [{"text": text, "role": role} for text, role in items]


def body(attempt_steps: list[dict] | None = None, text: str | None = None, **kw) -> dict:
    payload = {
        "problem_id": "P-SIDE",
        "problem_latex": PROBLEM,
        "problem_skills": SKILLS,
        "student_id": "S-SIDE",
        "correct_solution": SOLUTION,
    }
    if attempt_steps is not None:
        payload["solution_steps"] = attempt_steps
    if text is not None:
        payload["solution_text"] = text
    payload.update(kw)
    return payload


def post(attempt_id: str, payload: dict):
    return client.post(URL.format(attempt_id=attempt_id), json=payload)


@pytest.fixture(autouse=True)
def _fresh():
    reset_knowledge()
    reset_repository()
    yield
    reset_knowledge()
    reset_repository()


# ===========================================================================
# 정상 경로 — main + side_work
# ===========================================================================

def test_main_and_side_work_returns_200_with_step_roles():
    r = post(
        "SW1",
        body(
            steps(
                ("3x^2+2x=0", "main"),
                ("3x*x=3x^2", "side_work"),
                ("x(3x+2)=0", "main"),
            )
        ),
    )
    assert r.status_code == 200
    b = r.json()
    assert b["analysis_status"] == "ANALYZED"
    assert b["correct"] is True

    # 전체 목록 기준 순서·index 가 유지된다
    assert b["steps_latex"] == ["3x^2+2x=0", "3x*x=3x^2", "x(3x+2)=0"]
    assert [s["step_no"] for s in b["step_list"]] == [1, 2, 3]
    assert [s["step_role"] for s in b["step_list"]] == ["main", "side_work", "main"]

    side = b["step_list"][1]
    assert b["valid"][1] is None
    assert side["is_correct"] is None
    assert side["status"] == "unreviewable"
    assert side["unrecognized"] is False
    assert side["aligned_solution_step_no"] is None

    # main 단계는 정상 판정·정렬된다
    assert b["valid"][0] is True
    assert b["valid"][2] is True
    assert [s["is_correct"] for s in (b["step_list"][0], b["step_list"][2])] == [
        True,
        True,
    ]
    assert b["step_list"][0]["aligned_solution_step_no"] == 1
    assert b["step_list"][2]["aligned_solution_step_no"] == 2

    # 곁계산은 오류·관측을 만들지 않는다
    assert b["errors"] == []
    assert b["error_step"] is None
    assert b["first_error_step_index"] is None
    assert len(b["observations"]) == 1
    assert 2 not in b["unrecognized"]


def test_side_work_that_would_be_an_error_is_ignored():
    """곁계산 줄은 그 자체로는 동치가 아니지만 주 흐름의 연쇄를 끊지 않는다."""
    r = post(
        "SW2",
        body(
            steps(
                ("3x^2+2x=0", "main"),
                ("3x*x=0", "side_work"),  # 판정 대상이면 오류가 될 식
                ("x(3x+2)=0", "main"),
            )
        ),
    )
    assert r.status_code == 200
    b = r.json()
    assert b["analysis_status"] == "ANALYZED"
    assert b["errors"] == []
    assert b["error_step"] is None
    assert b["valid"] == [True, None, True]


def test_error_step_never_points_at_side_work():
    r = post(
        "SW3",
        body(
            steps(
                ("3x^2+2x=0", "main"),
                ("3x*x=3x^2", "side_work"),
                ("x(3x+2)=1", "main"),  # 실제 오류 (동치 아님)
            )
        ),
    )
    assert r.status_code == 200
    b = r.json()
    assert b["correct"] is False
    assert b["valid"] == [True, None, False]
    assert [e["step_no"] for e in b["errors"]] == [3]
    assert b["error_step"] == b["first_error_step_index"] == 3
    assert 2 not in [e["step_no"] for e in b["errors"]]


def test_idempotent_repeat_with_solution_steps_returns_same_analysis():
    payload = body(
        steps(
            ("3x^2+2x=0", "main"),
            ("3x*x=3x^2", "side_work"),
            ("x(3x+2)=0", "main"),
        )
    )
    first = post("SW4", payload)
    second = post("SW4", payload)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert second.json()["analysis_count"] == 1


# ===========================================================================
# 하위호환 — legacy solution_text
# ===========================================================================

def test_legacy_solution_text_reports_unknown_step_role():
    r = post("SW-LEGACY", body(text="3x^2+2x=0\nx(3x+2)=0"))
    assert r.status_code == 200
    b = r.json()
    assert b["analysis_status"] == "ANALYZED"
    assert b["correct"] is True
    assert [s["step_role"] for s in b["step_list"]] == ["unknown", "unknown"]
    assert [s["status"] for s in b["step_list"]] == ["correct", "correct"]
    assert b["valid"] == [True, True]
    assert b["errors"] == []


# ===========================================================================
# 422 E_BAD_SOLUTION_INPUT
# ===========================================================================

def _assert_bad_input(r, reason: str) -> None:
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "E_BAD_SOLUTION_INPUT"
    assert detail["reason"] == reason
    assert "analysis_status" not in detail, "요청 형식 오류에 analysis_status 가 섞였다"


def test_both_inputs_rejected_as_conflicting():
    r = post(
        "SW-E1",
        body(
            steps(("3x^2+2x=0", "main"), ("x(3x+2)=0", "main")),
            text="3x^2+2x=0\nx(3x+2)=0",
        ),
    )
    _assert_bad_input(r, "conflicting_input")


def test_no_input_rejected_as_missing():
    r = post("SW-E2", body())
    _assert_bad_input(r, "missing_input")


def test_all_side_work_rejected_as_no_main_step():
    r = post("SW-E3", body(steps(("3x*x=3x^2", "side_work"), ("2+2=4", "side_work"))))
    _assert_bad_input(r, "no_main_step")


def test_unknown_role_rejected_as_invalid_role():
    r = post(
        "SW-E4",
        body(steps(("3x^2+2x=0", "main"), ("3x*x=3x^2", "hint"))),
    )
    _assert_bad_input(r, "invalid_role")


def test_attached_to_step_no_is_not_supported():
    """v1 미지원 필드는 extra='forbid' 로 거절된다 (조용히 무시하지 않는다)."""
    r = post(
        "SW-E5",
        body(
            [
                {"text": "3x^2+2x=0", "role": "main"},
                {"text": "3x*x=3x^2", "role": "side_work", "attached_to_step_no": 1},
            ]
        ),
    )
    assert r.status_code == 422
    # pydantic 검증 오류(목록) — E_BAD_SOLUTION_INPUT 으로 변환하지 않는다
    assert isinstance(r.json()["detail"], list)


# ===========================================================================
# 단계 수 상한 — main 30 / side_work 30
#
# 상한 위반은 기존과 같은 E_INPUT_TOO_LARGE 다. 이 코드는 본문 크기 위반으로
# 413 으로 매핑돼 있다(tests/test_hygiene_fixes.py 가 고정). 새 코드를 만들지
# 않고 기존 계약을 그대로 쓴다.
# ===========================================================================

def test_31_main_steps_rejected():
    r = post("SW-L1", body(steps(*[("3x^2+2x=0", "main")] * 31)))
    assert r.status_code == 413
    assert r.json()["detail"]["code"] == "E_INPUT_TOO_LARGE"


def test_31_side_work_steps_rejected():
    items = [("3x^2+2x=0", "main")] + [("3x*x=3x^2", "side_work")] * 31
    r = post("SW-L2", body(steps(*items)))
    assert r.status_code == 413
    assert r.json()["detail"]["code"] == "E_INPUT_TOO_LARGE"


def test_30_main_and_30_side_work_allowed():
    items = [("3x^2+2x=0", "main")] * 30 + [("3x*x=3x^2", "side_work")] * 30
    r = post("SW-L3", body(steps(*items)))
    assert r.status_code == 200
    assert r.json()["analysis_status"] == "ANALYZED"
    assert r.json()["correct"] is True
    assert len(r.json()["step_list"]) == 60
