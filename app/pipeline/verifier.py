from __future__ import annotations

from dataclasses import dataclass, field

from sympy import Eq, Poly, count_ops, expand, simplify, solve

from .forms import form_matches
from .notation import has_function_notation
from .parser import parse_line

# solve() 복잡도 가드 — 고차/비다항식은 풀이 시도 자체를 보류한다.
# 기획서 범위는 중학 방정식(최고 이차)이므로 여유 상한 4차.
# (검토 시 발견: x^99=1 입력이 solve()에서 무기한 hang → 판정 보류로 전환)
_MAX_DEGREE = 4
_MAX_OPS_NONPOLY = 300
# S2: 차수만으로 통과시키면 저차식도 solve() 비용이 급증한다(2차식 200단계 13초).
# 연산량/항 개수를 함께 검사해 '빠르지만 무거운' 입력을 걸러낸다.
_MAX_OPS = 120
_MAX_TERMS = 40
# S2: 요청 1건당 solve() 호출 횟수 예산. SymPy solve()는 실행 중 인터럽트가
# 어려워 wall-clock timeout 대신 결정론적 횟수 예산을 채택했다.
# 예산 소진 시 이후 비교는 False가 아니라 None(검증 불가)로 남긴다 (ADR-03).
# _MAX_STEPS(30) × 단계당 2회 = 60회에 여유를 둔다.
_MAX_SOLVE_CALLS = 80


@dataclass
class Verdict:
    steps: list[str]
    parsed: list
    valid: list[bool | None]     # steps[i]가 steps[i-1]로부터 유효한지 (None = 판정 보류)
    first_error_index: int | None  # 0-based
    unrecognized: list[int]      # 1-based 줄 번호
    # steps[i]를 대조한 기준 줄 번호(1-based). None이면 문제식이 기준이다.
    # Phase 6의 Error.ref_step_no가 이 값을 사용한다 (additive).
    ref_step_no: list[int | None] = field(default_factory=list)
    # --- A6 P1 (표현식 모드) ---
    # 판정을 보류해야 하는 사유. 하나라도 있으면 analysis_status=REVIEW_REQUIRED.
    review_reasons: list[str] = field(default_factory=list)
    # 마지막 줄이 target_form 을 만족하지 못한 단계(0-based). 없으면 None.
    form_violation_index: int | None = None
    # --- 최종 답 제시 여부 (응답 전용, additive) ---
    # true=마지막 단계가 문제가 요구한 최종 답을 모두 포함, false=최종 답 아님
    # 확정, None=판단 불가(대상 변수 불명·target_form 없음·인식 불확실 등).
    # correct 와 독립이다. 판단할 수 없으면 False 가 아니라 None 으로 남긴다.
    final_answer_present: bool | None = None


def _side_indices(roles: list[str] | None, count: int) -> set[int]:
    """곁계산(side_work) 단계의 0-based index 집합.

    ``roles`` 가 없으면(legacy ``solution_text`` 경로) 빈 집합이다 — 기존 동작을
    바꾸지 않는다. 길이가 맞지 않는 roles 는 계약 위반이므로 추측하지 않고
    무시한다(모든 단계를 판정 대상으로 둔다).
    """
    if not roles or len(roles) != count:
        return set()
    return {i for i, role in enumerate(roles) if role == "side_work"}


def _mask_side(values: list, side: set[int]) -> list:
    """곁계산 index 를 None 으로 가린 복사본. (parsed 목록 투명화 공용)"""
    if not side:
        return list(values)
    return [None if i in side else value for i, value in enumerate(values)]


def _free_symbols(*nodes) -> set:
    syms = set()
    for node in nodes:
        if node is None:
            continue
        if node[0] == "eq":
            syms |= node[1].free_symbols | node[2].free_symbols
        else:
            syms |= node[1].free_symbols
    return syms


def _too_complex(expr) -> bool:
    """solve() 호출 전 복잡도 검사. 과다하면 True (판정 보류 사유).

    S2 수정: 기존에는 다항식 차수가 _MAX_DEGREE 이하면 즉시 반환해
    count_ops 검사에 도달하지 못했다(가드가 사실상 무력). 이제 연산량과
    항 개수를 함께 검사한다.
    """
    if count_ops(expr) > _MAX_OPS:
        return True
    syms = sorted(expr.free_symbols, key=str)
    if not syms:
        return False
    try:
        poly = Poly(expr, *syms)
    except Exception:
        return count_ops(expr) > _MAX_OPS_NONPOLY  # 비다항식(분수·근 등)
    if poly.degree() > _MAX_DEGREE:
        return True
    return len(poly.terms()) > _MAX_TERMS


def _node_too_complex(node) -> bool:
    if node is None:
        return False
    if node[0] == "eq":
        try:
            return _too_complex(node[1] - node[2])
        except Exception:
            return True
    return _too_complex(node[1])


# ---------------------------------------------------------------------------
# 최종 답 제시 여부 (final_answer_present) — 응답 전용 additive 판정.
# 값의 정오는 보지 않는다(그것은 correct 의 몫). '마지막 줄이 문제가 요구한
# 최종 답을 모두 담는가'만 형태·개수로 판정한다. 판단 불가는 None (ADR-03).
# ---------------------------------------------------------------------------

# 해를 여러 줄로 나눠 쓴 답 블록(x=3 / x=-3)이 실제 해집합과 일치하면,
# 단계 동치 판정만으로는 오답이 되므로 판정을 보류한다 (AI② 제안).
REVIEW_SOLUTION_BLOCK = "solution_block_notation"


@dataclass(frozen=True)
class AnswerBlock:
    """마지막부터 연속된 '변수 = 상수' 줄 묶음(답 블록) 메타데이터.

    - ``present``: 기존 final_answer_present (블록의 서로 다른 값 개수 >= 해 개수)
    - ``start_index``: 답 블록 시작 인덱스(0-based). 블록이 없으면 None
    - ``values``: 블록이 제시한 서로 다른 상수값 (sympy)
    - ``solution_count``: 문제의 해 개수. 산출 실패면 None
    - ``solution_values``: 문제의 해 값 집합 (값 비교용, 비노출 내부 메타데이터)
    """

    present: bool | None
    start_index: int | None
    values: set
    solution_count: int | None
    solution_values: frozenset = frozenset()


def _solution_value(node, target):
    """단계가 'target = 상수' (또는 '상수 = target') 꼴이면 그 상수값을 돌려준다.

    해 진술이 아니면 None. 상수 쪽에 변수가 남아 있으면(x=x, x=y, x=2y)
    해 하나를 확정한 진술이 아니므로 None 이다.
    """
    if node is None or node[0] != "eq":
        return None
    lhs, rhs = node[1], node[2]
    if lhs == target and not rhs.free_symbols:
        return rhs
    if rhs == target and not lhs.free_symbols:
        return lhs
    return None


def _answer_block_equation(
    problem,
    parsed: list,
    budget: _SolveBudget | None,
    skip: set[int] | None = None,
) -> AnswerBlock:
    """[equation] 마지막 답 블록이 해 진술인지 + 해 개수가 일치하는지.

    - 문제식 자유변수(target)가 정확히 1개일 때만 판정. 0개·2개 이상은 None.
    - 마지막 단계가 unrecognized/비어 있으면 None. 판단 대상은 뒤에서부터
      스캔한 '마지막 인식 단계'이지만, 목록의 마지막 요소가 인식되지 않았다면
      그 뒤에 내용이 있을 수 있으므로 단정하지 않는다.
    - 마지막 단계가 항등식/모순식(3=3, 0=5)이면 False.
    - 2x=6 처럼 아직 정리되지 않은 동치식이면 False (correct=true 여도).
    - 해를 여러 줄로 나눠 쓴 경우(x=3 / x=-3)를 위해, 마지막부터 연속된
      'target = 상수' 줄 묶음을 최종 답 블록으로 보고 서로 다른 값의 개수를 센다.
    - 문제가 가진 해의 개수보다 적게 제시하면 False. 값의 정오는 보지 않는다.
    - 해 개수 산출 실패(solve 실패, 항등/모순 문제, 매개변수 해)는 None.

    ``budget`` 은 verify() 가 단계 비교에 이미 쓴 것과 같은 예산이다 — 밖에서
    새 solve() 를 호출하면 S2 예산 집계가 깨지므로 반드시 이 예산을 그대로 쓴다.
    해 값 집합(``solution_values``)은 verify() 의 보류 판정이 추가 solve 없이
    값 비교를 할 수 있도록 함께 돌려준다.

    ``skip`` 은 곁계산(side_work) 단계의 0-based index 다. 곁계산은 판정 대상이
    아니므로 답 블록 스캔에서 건너뛴다 — 마지막 줄이 곁계산이어도 주 흐름의
    최종 답 판정이 흐려지지 않게 한다.
    """
    unknown = AnswerBlock(present=None, start_index=None, values=set(),
                          solution_count=None)
    if problem is None or problem[0] != "eq":
        return unknown  # 대상 변수 불명 (문제식 미인식/등식 아님)
    syms = sorted(problem[1].free_symbols | problem[2].free_symbols, key=str)
    if len(syms) != 1:
        return unknown  # 자유변수 0개 또는 2개 이상
    target = syms[0]
    skipped = skip or set()
    last_judged = next(
        (i for i in range(len(parsed) - 1, -1, -1) if i not in skipped), None
    )
    if (
        last_judged is None
        or parsed[last_judged] is None
        or parsed[last_judged][0] != "eq"
    ):
        return unknown  # 마지막 단계가 unrecognized/비어 있음 — 단정하지 않는다

    if _solution_value(parsed[last_judged], target) is None:
        # 항등/모순·미정리(2x=6, x^2=9)·다른 변수 등 — 해 진술이 아니다
        return AnswerBlock(present=False, start_index=None, values=set(),
                           solution_count=None)

    # 이 지점에서 마지막 줄은 'target = 상수' 꼴의 해 진술이다.
    # 문제가 가진 해의 개수를 세어 제시 개수와 비교한다.
    if _node_too_complex(problem):
        return unknown  # 개수 산출 자체가 무거운 입력 — 추측하지 않는다
    if budget is not None and not budget.take(1):
        return unknown  # S2 예산 소진 — False 로 단정하지 않는다
    try:
        sols = solve(Eq(problem[1], problem[2]), target, dict=True)
    except Exception:
        return unknown
    if not isinstance(sols, list) or not sols:
        return unknown  # 항등식/모순 문제·solve 실패 — 개수 산출 실패
    solution_values: set = set()
    for sol in sols:
        if not isinstance(sol, dict) or target not in sol:
            return unknown
        value = sol[target]
        if value.free_symbols:
            return unknown  # 매개변수 해 — 개수 산출 애매
        solution_values.add(value)

    # 마지막부터 연속된 'target = 상수' 묶음이 최종 답 블록이다.
    # 해를 여러 줄로 나눠 쓴 표기(x=3 / x=-3)를 부분 풀이로 오판하지 않는다.
    presented = set()
    start_index: int | None = None
    for index in range(len(parsed) - 1, -1, -1):
        if index in skipped:
            continue  # 곁계산은 답 블록을 끊지 않는다
        value = _solution_value(parsed[index], target)
        if value is None:
            break  # 해 진술이 끊기면 거기까지가 답 블록이다
        presented.add(value)
        start_index = index
    return AnswerBlock(
        present=len(presented) >= len(sols),
        start_index=start_index,
        values=presented,
        solution_count=len(sols),
        solution_values=frozenset(solution_values),
    )


def _values_match(presented: set, solutions: frozenset) -> bool:
    """답 블록의 값 집합이 문제의 해집합과 '값까지' 일치하는지.

    개수만 같고 값이 다르면(진짜 오답) 일치가 아니다. 비교는 simplify 차이 0.
    """
    if not presented or len(presented) != len(solutions):
        return False
    try:
        return all(
            any(simplify(value - solution) == 0 for solution in solutions)
            for value in presented
        )
    except Exception:
        return False  # 비교 실패 — 보류 사유를 붙이지 않는다(추측 금지)


def _is_solution_block_review(
    block: AnswerBlock, valid: list[bool | None], unrecognized: list[int]
) -> bool:
    """분기 답안을 REVIEW_REQUIRED 로 보류해야 하는지 (verify() 내부용).

    모두 만족할 때만 True:
    1) 문제가 단일 변수 등식 — 답 블록/해 개수 산출이 성립한 경우에 한함
    2) 답 블록의 서로 다른 값 집합 == 문제의 해집합 (값까지 일치)
    3) valid=False 인 인덱스가 **하나라도 있고**, 모두 답 블록 안에 있음
       (블록 밖에 독립 오류가 있으면 정상 분석 경로를 유지한다)
    4) unrecognized 없음

    조건 3의 '하나라도'는 필수다 — 블록 줄들이 동치로 통과한 경우(2x=6 / x=3)
    는 보류할 이유가 없다.
    """
    if block.start_index is None or block.solution_count is None:
        return False
    if unrecognized:
        return False
    if not _values_match(block.values, block.solution_values):
        return False
    false_indices = [index for index, verdict in enumerate(valid) if verdict is False]
    if not false_indices:
        return False
    return all(index >= block.start_index for index in false_indices)


def _final_answer_present_expression(
    parsed: list, target_form: str | None, skip: set[int] | None = None
) -> bool | None:
    """[expression] target_form 이 있고 마지막 단계가 단일 식이면 형태로 판정.

    target_form 이 없으면 항상 None. 마지막 단계가 등식이면 REVIEW_REQUIRED
    경로이므로 여기에 도달하지 않고, 인식 실패/빈 식이면 None.
    ``skip``(곁계산 index)은 판정 대상이 아니므로 건너뛴다.
    """
    if target_form is None:
        return None
    skipped = skip or set()
    last_judged = next(
        (i for i in range(len(parsed) - 1, -1, -1) if i not in skipped), None
    )
    if last_judged is None or parsed[last_judged] is None:
        return None
    if parsed[last_judged][0] != "expr":
        return None
    return form_matches(parsed[last_judged][1], target_form)


class _SolveBudget:
    """verify() 1회 호출에 대한 solve() 호출 횟수 예산 (S2).

    소진 이후의 비교는 False가 아니라 None(검정 불가)이 되어,
    예산 초과가 오답으로 오판되는 일이 없도록 한다 (ADR-03).
    """

    def __init__(self, limit: int = _MAX_SOLVE_CALLS) -> None:
        self.limit = limit
        self.used = 0

    def take(self, count: int = 1) -> bool:
        if self.used + count > self.limit:
            return False
        self.used += count
        return True


def _is_nonzero_multiple(a, b) -> bool:
    """a가 b의 '0이 아닌 상수배'인가 — 등식 동치의 충분조건 (S1).

    잔차가 서로 상수배이면 해 집합이 반드시 같으므로 solve() 없이 True를 확정한다.
    True만 반환하고 False를 반환하지 않는다: 실패 시 기존 solve 경로로 위임해
    1변수 판정(예: x^2=0 ↔ x=0 동치, x^2=16 ↮ x=4 비동치)을 그대로 보존한다.
    """
    try:
        if a == 0 or b == 0:
            return False
        ratio = simplify(a / b)
        if ratio.free_symbols:  # 아직 상수가 아님
            return False
        if ratio == 0:
            return False
        return ratio.is_real is not False
    except Exception:
        return False


def _residual_kind(residual) -> str:
    """등식의 잔차(좌변-우변)를 해 집합 기준으로 분류한다.

    - ``identity``: 잔차가 항등적으로 0 → 해 집합 = **전체 실수**
    - ``contradiction``: 잔차가 0 이 아닌 상수 → 해 집합 = **공집합**
    - ``other``: 그 외 → 해 집합은 solve() 로 구해야 한다

    sympy ``solve()`` 는 항등식과 모순을 **둘 다 ``[]``** 로 돌려준다. 그래서 두 경우를
    구분하지 않으면 ``_same_solution_set([], [])`` 가 True 가 되어
    "모든 x" 와 "해 없음" 을 동치로 오판한다.

    실측(S1-3): ``5x-3=5x-3``(항등식) ↔ ``5x-3=5x-2``(모순) 이 True 로 나왔다.

    비용: 핫패스(모든 등식 쌍)에서 부르지 않는다. **solve() 결과가 한쪽이라도 빈
    경우에만** ``_compare_degenerate`` 를 통해 호출된다. 그래서 여기서는
    ``simplify`` 대신 ``expand`` 로 충분하다(다항식 전개가 훨씬 싸다).
    """
    try:
        expanded = expand(residual)
    except Exception:
        return "other"
    try:
        if expanded.free_symbols:
            return "other"
        return "identity" if expanded == 0 else "contradiction"
    except Exception:
        return "other"


def _compare_degenerate(a, b) -> bool | None:
    """한쪽이라도 solve() 결과가 빈 경우의 동치 판정.

    ``solve()`` 는 **항등식(모든 x)** 과 **모순(해 없음)** 을 구분하지 못하고 둘 다
    ``[]`` 로 준다. 이 경로에서만 잔차 종류를 확인해 둘을 갈라낸다.

    - 두 쪽 모두 확정(항등식/모순)이면 **같은 종류일 때만** 동치
    - 한쪽만 항등식이면 다른 쪽은 '모든 실수'일 수 없다 → 비동치
    - 그 외(모순 ↔ 일반식, 해석 불가 ↔ …)는 보류(None)

    핫패스(양쪽 모두 해가 있는 보통 비교)에서는 부르지 않는다. 희귀 경로이므로
    ``simplify`` 를 써도 된다.
    """
    ka = _residual_kind(a[1] - a[2])
    kb = _residual_kind(b[1] - b[2])
    if ka != "other" and kb != "other":
        return ka == kb
    if ka == "identity" or kb == "identity":
        return False
    try:
        if simplify((a[1] - a[2]) - (b[1] - b[2])) == 0:
            return True
    except Exception:
        return None
    return None


def _normalize_solutions(sols) -> tuple[frozenset, bool] | None:
    """solve(..., dict=True) 결과를 비교 가능한 형태로 정규화.

    반환: (정규화한 해 집합, 매개변수 해 포함 여부). 정규화 불가 시 None.
    """
    normalized: set[tuple[tuple[str, str], ...]] = set()
    parametric = False
    for sol in sols:
        if not isinstance(sol, dict):
            return None
        items: list[tuple[str, str]] = []
        for sym, val in sol.items():
            try:
                val = simplify(val)
            except Exception:
                return None
            if val.free_symbols:
                parametric = True
            items.append((str(sym), str(val)))
        normalized.add(tuple(sorted(items)))
    return frozenset(normalized), parametric


def _multivariate_equivalent(a, b, syms, budget: _SolveBudget | None) -> bool | None:
    """다변수 등식 동치 판정 (S1).

    기존 잔차 차이 비교는 0이 아닌 상수배를 구분하지 못해
    'x+y=3 ↔ 2x+2y=6'을 비동치로 오판했다. 시스템 해 집합을 비교한다.
    미해석·조건부 결과는 추측하지 않고 None으로 남긴다 (ADR-03).
    """
    if budget is not None and not budget.take(2):
        return None
    try:
        sa = solve([Eq(a[1], a[2])], syms, dict=True)
        sb = solve([Eq(b[1], b[2])], syms, dict=True)
    except Exception:
        return None
    if not isinstance(sa, list) or not isinstance(sb, list):
        return None
    if not sa and not sb:
        # solve() 가 [] 를 준 경우: 항등식('모든 실수')과 모순('해 없음')을 갈라낸다
        return _compare_degenerate(a, b)
    if not sa or not sb:
        return False  # 한쪽만 해 없음 → 확정적 비동치
    na = _normalize_solutions(sa)
    nb = _normalize_solutions(sb)
    if na is None or nb is None:
        return None
    if na[0] == nb[0]:
        return True
    if na[1] or nb[1]:
        return None  # 매개변수 해의 파라미터 표현이 달라 단순 비교 불가
    return False


def _same_solution_set(a, b) -> bool:
    if len(a) != len(b):
        return False
    return all(any(simplify(x - y) == 0 for y in b) for x in a)


def equivalent(a, b, budget: _SolveBudget | None = None) -> bool | None:
    """두 단계가 수학적으로 동치인지.

    등식 쌍이면 동치 판정, 식 쌍이면 잔차 비교.
    판정할 수 없으면 None (오답으로 단정하지 않음 — ADR-03).

    S1: ① 잔차가 '0이 아닌 상수배'면 solve() 없이 True를 확정하고(fast path)
        ② 다변수는 시스템 해 집합을 비교한다. fast path가 False를 반환하지
        않으므로 1변수 기존 판정은 원천적으로 보존된다.
        (x^2=0 ↔ x=0 은 계속 동치, x^2=16 ↮ x=4 는 계속 비동치)
    S3: 항등식(잔차 0)과 모순(잔차=0 아닌 상수)을 구분한다. solve() 가 둘 다
        [] 로 반환해 '모든 x' 와 '해 없음' 이 동치로 오판되던 문제를 막는다.
        분류는 **한쪽이라도 해 집합이 빈 희귀 경로에서만** 수행한다(핫패스 비용 없음).
    """
    if a is None or b is None:
        return None
    if a[0] == "eq" and b[0] == "eq":
        syms = sorted(_free_symbols(a, b), key=str)
        if not syms:
            # 변수 없는 등식(모순 등)은 기존 잔차 비교 동작을 유지한다
            try:
                return simplify((a[1] - a[2]) - (b[1] - b[2])) == 0
            except Exception:
                return None
        if _node_too_complex(a) or _node_too_complex(b):
            return None  # solve()가 과도하게 오래 걸리는 입력 — 추측하지 않고 보류
        if _is_nonzero_multiple(a[1] - a[2], b[1] - b[2]):
            return True
        if len(syms) == 1:
            if budget is not None and not budget.take(2):
                return None
            try:
                sols_a = solve(Eq(a[1], a[2]), syms[0])
                sols_b = solve(Eq(b[1], b[2]), syms[0])
            except Exception:
                # solve() 실패 시에도 '잔차가 동일'은 동치의 충분조건이다.
                # (비충분조건인 잔차 '차이' 비교로 False를 만들지 않는다)
                try:
                    return simplify((a[1] - a[2]) - (b[1] - b[2])) == 0
                except Exception:
                    return None
            if not sols_a or not sols_b:
                # 희귀 경로(해 없음/항등식) — 이때만 종류를 분류한다(핫패스 비용 회피)
                return _compare_degenerate(a, b)
            return _same_solution_set(sols_a, sols_b)
        return _multivariate_equivalent(a, b, syms, budget)
    if a[0] == "expr" and b[0] == "expr":
        try:
            if _too_complex(a[1]) or _too_complex(b[1]):
                return None
            return simplify(a[1] - b[1]) == 0
        except Exception:
            return None
    return None  # 등식/식 혼합 — MVP에서는 보류


def verify(
    problem_latex: str, steps: list[str], roles: list[str] | None = None
) -> Verdict:
    """단계별 동치 판정 → valid[], 첫 오류 줄, 인식 실패 줄.

    - 등식이 아닌 줄(식 단독)과 파싱 실패 줄은 모두 unrecognized로 분리한다 (ADR-03).
    - 인식 실패 줄은 판정에서 제외하되, 그 뒤의 인식 성공 줄은 '바로 앞의 판정
      가능 줄'과 대조한다. 안 그러면 인식 실패 뒤의 오류가 통째로 누락된다.

    ``roles`` 는 요청이 명시한 단계 역할 목록(``main`` | ``side_work``)이다.
    곁계산은 판정 대상이 아니므로 **투명 단계**로 만든다 — ``parsed[i] = None``
    으로 두어 기존 '인식 실패 줄 건너뛰기' 로직이 main→main 을 직접 대조하고,
    ``valid[i] = None`` 이 된다. 곁계산은 인식 실패가 아니므로 ``unrecognized``
    에도 넣지 않는다. ``roles`` 가 없으면(legacy) 기존과 완전히 동일하다.
    """
    if not steps:
        return Verdict(steps=[], parsed=[], valid=[], first_error_index=None, unrecognized=[])

    side = _side_indices(roles, len(steps))
    raw = [parse_line(s) for s in steps]
    problem = parse_line(problem_latex)
    if problem is not None and problem[0] != "eq":
        problem = None  # 문제식은 등식이어야 판정 가능

    # 등식만 판정 대상 — 식 단독 줄은 판정 불가로 간주 (unrecognized 포함).
    # 곁계산은 역할로 표시된 단계라 인식 여부와 무관하게 판정 대상이 아니다.
    parsed = [
        None if i in side else (p if (p is not None and p[0] == "eq") else None)
        for i, p in enumerate(raw)
    ]
    unrecognized = [i + 1 for i, p in enumerate(parsed) if p is None and i not in side]

    if any(has_function_notation(steps[i]) for i in range(len(steps)) if i not in side):
        # 함수 표기는 P1 범위 밖이고, parse_line 이 f(x) 를 f*x 로 오독한다.
        # 판정을 보류해 정답/오답을 단정하지 않는다 (ADR-03).
        return Verdict(
            steps=steps,
            parsed=parsed,
            valid=[None] * len(steps),
            first_error_index=None,
            unrecognized=unrecognized,
            ref_step_no=[None] * len(steps),
            review_reasons=[REVIEW_FUNCTION_NOTATION],
        )

    budget = _SolveBudget()  # S2: 요청 1건당 solve() 호출 횟수 상한

    def _compare(i: int) -> tuple[bool | None, int | None]:
        """(동치 판정, 대조 기준 줄 번호 1-based). 기준이 없으면 None(문제식)."""
        if parsed[i] is None:
            return None, None
        j = i - 1
        while j >= 0 and parsed[j] is None:
            j -= 1  # 인식 실패 줄 건너뛰고 이전 판정 가능 줄과 대조
        if j >= 0:
            return equivalent(parsed[j], parsed[i], budget), j + 1
        if problem is None:
            return None, None
        return equivalent(problem, parsed[i], budget), None

    comparisons = [_compare(i) for i in range(len(steps))]
    valid = [v for v, _ in comparisons]
    ref_step_no = [r for _, r in comparisons]
    first_error = next((i for i, v in enumerate(valid) if v is False), None)

    # 분기 답안(해를 여러 줄로 쓴 표기)이 값까지 정확하면, 단계 동치 판정만으로
    # 오답 확정하지 않고 REVIEW_REQUIRED 로 보류한다. correct 를 true 로 덮지 않는다.
    block = _answer_block_equation(problem, parsed, budget, skip=side)
    reasons: list[str] = []
    if _is_solution_block_review(block, valid, unrecognized):
        reasons.append(REVIEW_SOLUTION_BLOCK)

    return Verdict(
        steps=steps,
        parsed=parsed,
        valid=valid,
        first_error_index=first_error,
        unrecognized=unrecognized,
        ref_step_no=ref_step_no,
        review_reasons=reasons,
        final_answer_present=block.present,
    )


# ---------------------------------------------------------------------------
# A6 P1 — 표현식 모드
# ---------------------------------------------------------------------------

REVIEW_EXPRESSION_EQ_LINE = "equation_line_in_expression_mode"
REVIEW_EXPRESSION_PROBLEM_NOT_EXPR = "expression_problem_not_expression"
REVIEW_FUNCTION_NOTATION = "function_notation_in_solution"


def verify_expression(
    problem_latex: str,
    steps: list[str],
    target_form: str | None = None,
    roles: list[str] | None = None,
) -> Verdict:
    """표현식(전개·인수분해·계산) 문제의 단계별 동치 + 형태 검사.

    계약 §3.1:
      1) 첫 줄은 문제식과 동치
      2) 이후 줄은 직전 판정 가능 줄과 동치
      3) target_form 이 있으면 마지막 판정 줄의 형태를 검사

    안전장치(계약 §5 S2 / B3):
      - 문제식이 등식이면(유형 오분류 가능) 판정하지 않고 REVIEW_REQUIRED
      - 풀이 줄에 등식이 있으면 판정하지 않고 REVIEW_REQUIRED
        (조용히 true/false 를 내면 오판이 저장된다)

    판정 불가는 False 가 아니라 None 으로 남긴다(ADR-03).

    ``roles`` 의 곁계산(side_work)은 verify() 와 동일하게 투명 단계로 둔다 —
    ``valid=None``, 인식 실패 목록 제외, 위 안전장치(등식 줄/함수 표기) 검사에서도
    제외한다.
    """
    if not steps:
        return Verdict(steps=[], parsed=[], valid=[], first_error_index=None, unrecognized=[])

    side = _side_indices(roles, len(steps))
    problem = parse_line(problem_latex)
    raw = [parse_line(step) for step in steps]
    unrecognized = [
        i + 1 for i, node in enumerate(raw) if node is None and i not in side
    ]

    if any(has_function_notation(steps[i]) for i in range(len(steps)) if i not in side):
        # 함수 표기는 P1 범위 밖. f(2) 가 f*2 로 오독되므로 판정하지 않는다.
        return Verdict(
            steps=steps,
            parsed=_mask_side(raw, side),
            valid=[None] * len(steps),
            first_error_index=None,
            unrecognized=unrecognized,
            ref_step_no=[None] * len(steps),
            review_reasons=[REVIEW_FUNCTION_NOTATION],
        )

    if problem is None or problem[0] != "expr":
        # 유형 선언(expression)과 실제 문제식이 어긋남 — 단정하지 않는다.
        return Verdict(
            steps=steps,
            parsed=_mask_side(raw, side),
            valid=[None] * len(steps),
            first_error_index=None,
            unrecognized=unrecognized,
            ref_step_no=[None] * len(steps),
            review_reasons=[REVIEW_EXPRESSION_PROBLEM_NOT_EXPR],
        )

    if any(
        node is not None and node[0] == "eq"
        for i, node in enumerate(raw)
        if i not in side
    ):
        # 표현식 문제인데 학생이 등식으로 썼다 → 문제 유형 오분류 가능성.
        return Verdict(
            steps=steps,
            parsed=_mask_side(raw, side),
            valid=[None] * len(steps),
            first_error_index=None,
            unrecognized=unrecognized,
            ref_step_no=[None] * len(steps),
            review_reasons=[REVIEW_EXPRESSION_EQ_LINE],
        )

    parsed = [
        node if (i not in side and node is not None and node[0] == "expr") else None
        for i, node in enumerate(raw)
    ]

    def _compare(i: int) -> tuple[bool | None, int | None]:
        """(동치 판정, 대조 기준 줄 번호 1-based). 기준이 없으면 None(문제식)."""
        if parsed[i] is None:
            return None, None
        j = i - 1
        while j >= 0 and parsed[j] is None:
            j -= 1  # 인식 실패 줄은 건너뛰고 이전 판정 가능 줄과 대조
        if j >= 0:
            return equivalent(parsed[j], parsed[i]), j + 1
        return equivalent(problem, parsed[i]), None

    comparisons = [_compare(i) for i in range(len(steps))]
    valid = [v for v, _ in comparisons]
    ref_step_no = [r for _, r in comparisons]
    first_error = next((i for i, v in enumerate(valid) if v is False), None)

    form_violation_index: int | None = None
    if target_form is not None and first_error is None:
        last_judged = max((i for i, node in enumerate(parsed) if node is not None), default=None)
        if last_judged is not None and not form_matches(
            parsed[last_judged][1], target_form
        ):
            # 동치는 모두 성립하지만 요구 형태를 충족하지 못했다.
            form_violation_index = last_judged
            first_error = last_judged

    return Verdict(
        steps=steps,
        parsed=parsed,
        valid=valid,
        first_error_index=first_error,
        unrecognized=unrecognized,
        ref_step_no=ref_step_no,
        form_violation_index=form_violation_index,
        final_answer_present=_final_answer_present_expression(
            parsed, target_form, skip=side
        ),
    )


__all__ = [
    "REVIEW_EXPRESSION_EQ_LINE",
    "REVIEW_EXPRESSION_PROBLEM_NOT_EXPR",
    "REVIEW_FUNCTION_NOTATION",
    "REVIEW_SOLUTION_BLOCK",
    "Verdict",
    "equivalent",
    "verify",
    "verify_expression",
]
