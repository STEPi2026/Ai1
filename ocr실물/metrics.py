"""OCR 텍스트 평가 지표 — CER / WER / Exact Match.

이 모듈은 **순수 함수**만 담는다. 파일·네트워크·API 호출이 없다.
평가 하네스(`evaluate_ocr.py`)와 단위 테스트가 함께 사용한다.

정규화
    기본은 Unicode NFKC + 공백 축약이다. OCR 원문과 정답 라벨의 표기 차이
    (전각/반각, 연속 공백, 줄바꿈)를 흡수하되, 수식 기호 자체는 바꾸지 않는다.
    ``remove_whitespace=True`` 는 CER 보조 지표(공백 제외)에만 쓴다.

지표
    CER = (치환 + 삭제 + 삽입) / 정답 문자 수
    WER = 토큰 단위 편집 거리 / 정답 토큰 수
    EM  = 정규화 텍스트가 완전히 같으면 1, 아니면 0
"""
from __future__ import annotations

import re
import unicodedata
from statistics import fmean

_WHITESPACE = re.compile(r"\s+")
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)

VALID_NORMALIZATIONS = ("nfkc", "raw")


def normalize_text(text: str | None, *, mode: str = "nfkc") -> str:
    """줄바꿈·제로폭 문자를 정리하고 선택적으로 NFKC 정규화한다."""
    if text is None:
        return ""
    if mode not in VALID_NORMALIZATIONS:
        raise ValueError(f"unknown normalization mode: {mode!r}")
    value = str(text).replace("\r\n", "\n").replace("\r", "\n")
    value = value.translate(_ZERO_WIDTH)
    if mode == "nfkc":
        value = unicodedata.normalize("NFKC", value)
    return value


def prepare_text(
    text: str | None,
    *,
    mode: str = "nfkc",
    sort_lines: bool = False,
    remove_whitespace: bool = False,
) -> str:
    """비교용 텍스트로 정리한다.

    - 빈 줄은 제거한다.
    - ``sort_lines`` 면 줄 순서를 정렬해 **내용 중심** 비교를 한다.
    - 기본은 줄바꿈을 공백으로 합친다(연속 공백 축약).
    - ``remove_whitespace`` 면 모든 공백을 제거한다(CER 보조 지표).
    """
    value = normalize_text(text, mode=mode)
    lines = [_WHITESPACE.sub(" ", line).strip() for line in value.split("\n")]
    lines = [line for line in lines if line]
    if sort_lines:
        lines = sorted(lines)
    joined = "\n".join(lines)
    if remove_whitespace:
        return _WHITESPACE.sub("", joined)
    return _WHITESPACE.sub(" ", joined).strip()


def _levenshtein(a, b) -> int:
    """문자열/토큰 목록의 Levenshtein 편집 거리."""
    if a == b:
        return 0
    if len(a) == 0:
        return len(b)
    if len(b) == 0:
        return len(a)
    # 메모리 절약: 짧은 쪽을 열로 둔다.
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, item_a in enumerate(a, 1):
        current = [i]
        for j, item_b in enumerate(b, 1):
            cost = 0 if item_a == item_b else 1
            current.append(
                min(
                    previous[j] + 1,          # 삭제
                    current[j - 1] + 1,       # 삽입
                    previous[j - 1] + cost,   # 치환/일치
                )
            )
        previous = current
    return previous[-1]


def levenshtein_distance(reference: str, hypothesis: str) -> int:
    """문자 단위 편집 거리."""
    return _levenshtein(reference, hypothesis)


def cer(reference: str, hypothesis: str) -> float:
    """문자 오류율. 정답이 비면 관례상 0(둘 다 비었음) 또는 1(OCR만 있음)."""
    if not reference:
        return 0.0 if not hypothesis else 1.0
    return _levenshtein(reference, hypothesis) / len(reference)


def wer(reference: str, hypothesis: str) -> float:
    """단어 오류율. 토큰은 공백 기준이다."""
    ref_tokens = reference.split()
    hyp_tokens = hypothesis.split()
    if not ref_tokens:
        return 0.0 if not hyp_tokens else 1.0
    return _levenshtein(ref_tokens, hyp_tokens) / len(ref_tokens)


def exact_match(reference: str, hypothesis: str) -> float:
    """정규화 텍스트 완전 일치 여부(1.0/0.0)."""
    return 1.0 if reference == hypothesis else 0.0


def evaluate_pair(
    reference: str | None,
    hypothesis: str | None,
    *,
    mode: str = "nfkc",
    sort_lines: bool = False,
) -> dict:
    """한 이미지의 정답/OCR 텍스트를 비교한다."""
    ref = prepare_text(reference, mode=mode, sort_lines=sort_lines)
    hyp = prepare_text(hypothesis, mode=mode, sort_lines=sort_lines)
    ref_compact = prepare_text(
        reference, mode=mode, sort_lines=sort_lines, remove_whitespace=True
    )
    hyp_compact = prepare_text(
        hypothesis, mode=mode, sort_lines=sort_lines, remove_whitespace=True
    )

    char_distance = _levenshtein(ref, hyp)
    char_distance_compact = _levenshtein(ref_compact, hyp_compact)
    ref_tokens = ref.split()
    hyp_tokens = hyp.split()
    word_distance = _levenshtein(ref_tokens, hyp_tokens)

    return {
        "cer": cer(ref, hyp),
        "cer_no_space": (
            0.0
            if not ref_compact and not hyp_compact
            else 1.0
            if not ref_compact
            else char_distance_compact / len(ref_compact)
        ),
        "wer": wer(ref, hyp),
        "exact_match": exact_match(ref, hyp),
        "exact_match_no_space": exact_match(ref_compact, hyp_compact),
        "char_edit_distance": char_distance,
        "ref_chars": len(ref),
        "hyp_chars": len(hyp),
        "char_edit_distance_no_space": char_distance_compact,
        "ref_chars_no_space": len(ref_compact),
        "hyp_chars_no_space": len(hyp_compact),
        "word_edit_distance": word_distance,
        "ref_words": len(ref_tokens),
        "hyp_words": len(hyp_tokens),
        "normalized_reference": ref,
        "normalized_hypothesis": hyp,
    }


def _mean(values) -> float | None:
    present = [value for value in values if value is not None]
    return fmean(present) if present else None


def _accuracy(value: float | None) -> float | None:
    return None if value is None else 1.0 - value


def _aggregate_evaluated(rows: list[dict]) -> dict:
    macro_cer = _mean(row.get("cer") for row in rows)
    macro_cer_no_space = _mean(row.get("cer_no_space") for row in rows)
    macro_wer = _mean(row.get("wer") for row in rows)
    macro_em = _mean(row.get("exact_match") for row in rows)
    macro_em_no_space = _mean(row.get("exact_match_no_space") for row in rows)

    total_char_distance = sum(row.get("char_edit_distance", 0) for row in rows)
    total_ref_chars = sum(row.get("ref_chars", 0) for row in rows)
    total_char_distance_no_space = sum(
        row.get("char_edit_distance_no_space", 0) for row in rows
    )
    total_ref_chars_no_space = sum(row.get("ref_chars_no_space", 0) for row in rows)
    total_word_distance = sum(row.get("word_edit_distance", 0) for row in rows)
    total_ref_words = sum(row.get("ref_words", 0) for row in rows)

    micro_cer = (
        total_char_distance / total_ref_chars if total_ref_chars else None
    )
    micro_cer_no_space = (
        total_char_distance_no_space / total_ref_chars_no_space
        if total_ref_chars_no_space
        else None
    )
    micro_wer = total_word_distance / total_ref_words if total_ref_words else None
    micro_em = (
        sum(1.0 for row in rows if row.get("exact_match") == 1.0) / len(rows)
        if rows
        else None
    )
    micro_em_no_space = (
        sum(1.0 for row in rows if row.get("exact_match_no_space") == 1.0) / len(rows)
        if rows
        else None
    )

    return {
        "count": len(rows),
        "macro": {
            "cer": macro_cer,
            "cer_no_space": macro_cer_no_space,
            "wer": macro_wer,
            "exact_match": macro_em,
            "exact_match_no_space": macro_em_no_space,
            "accuracy_cer": _accuracy(macro_cer),
            "accuracy_cer_no_space": _accuracy(macro_cer_no_space),
            "accuracy_wer": _accuracy(macro_wer),
        },
        "micro": {
            "cer": micro_cer,
            "cer_no_space": micro_cer_no_space,
            "wer": micro_wer,
            "exact_match": micro_em,
            "exact_match_no_space": micro_em_no_space,
            "accuracy_cer": _accuracy(micro_cer),
            "accuracy_cer_no_space": _accuracy(micro_cer_no_space),
            "accuracy_wer": _accuracy(micro_wer),
            "total_char_edit_distance": total_char_distance,
            "total_ref_chars": total_ref_chars,
            "total_char_edit_distance_no_space": total_char_distance_no_space,
            "total_ref_chars_no_space": total_ref_chars_no_space,
            "total_word_edit_distance": total_word_distance,
            "total_ref_words": total_ref_words,
        },
    }


def aggregate(rows: list[dict]) -> dict:
    """평가 행 전체를 macro/micro 및 그룹별로 집계한다.

    ``rows`` 중 ``status == "evaluated"`` 인 행만 지표에 포함한다.
    누락/오류 행은 ``counts`` 에 상태별로 센다.
    """
    evaluated = [row for row in rows if row.get("status") == "evaluated"]
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get("status") or "unknown")
        counts[key] = counts.get(key, 0) + 1

    groups: dict[str, dict] = {}
    for group in sorted({str(row.get("group") or "unassigned") for row in evaluated}):
        group_rows = [
            row
            for row in evaluated
            if str(row.get("group") or "unassigned") == group
        ]
        groups[group] = _aggregate_evaluated(group_rows)

    return {
        "counts": counts,
        "overall": _aggregate_evaluated(evaluated),
        "groups": groups,
    }
