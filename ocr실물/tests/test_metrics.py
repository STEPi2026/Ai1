"""CER/WER/Exact Match 지표 단위 테스트 (API 호출 없음)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import metrics  # noqa: E402


def test_normalize_nfkc_fullwidth():
    assert metrics.normalize_text("２ｘ＋３＝７") == "2x+3=7"


def test_prepare_collapses_whitespace():
    assert metrics.prepare_text(" 2x +\n3 =   7 ") == "2x + 3 = 7"


def test_prepare_sort_lines():
    assert metrics.prepare_text("b\na", sort_lines=True) == "a b"


def test_levenshtein_known_values():
    assert metrics.levenshtein_distance("kitten", "sitting") == 3
    assert metrics.levenshtein_distance("abc", "abc") == 0
    assert metrics.levenshtein_distance("", "abc") == 3


def test_cer_identical_is_zero():
    assert metrics.cer("2x+3=7", "2x+3=7") == 0.0


def test_cer_substitution():
    assert metrics.cer("abcd", "abxd") == pytest.approx(0.25)


def test_cer_insertion():
    assert metrics.cer("abc", "abxc") == pytest.approx(1 / 3)


def test_cer_deletion():
    assert metrics.cer("abc", "ac") == pytest.approx(1 / 3)


def test_cer_empty_convention():
    assert metrics.cer("", "") == 0.0
    assert metrics.cer("", "x") == 1.0


def test_wer_token_level():
    assert metrics.wer("a b c", "a x c") == pytest.approx(1 / 3)
    assert metrics.wer("a b", "a b c") == pytest.approx(0.5)
    assert metrics.wer("", "") == 0.0
    assert metrics.wer("", "a") == 1.0


def test_exact_match():
    assert metrics.exact_match("abc", "abc") == 1.0
    assert metrics.exact_match("abc", "abd") == 0.0


def test_evaluate_pair_space_sensitive_and_insensitive():
    scores = metrics.evaluate_pair("2x+3=7", "2x + 3 = 7")
    assert scores["cer"] > 0
    assert scores["cer_no_space"] == 0.0
    assert scores["exact_match"] == 0.0
    assert scores["exact_match_no_space"] == 1.0


def test_evaluate_pair_keys():
    scores = metrics.evaluate_pair("2x+3=7", "2x+3=1")
    for key in (
        "cer",
        "cer_no_space",
        "wer",
        "exact_match",
        "exact_match_no_space",
        "char_edit_distance",
        "ref_chars",
        "hyp_chars",
        "word_edit_distance",
        "ref_words",
        "hyp_words",
        "normalized_reference",
        "normalized_hypothesis",
    ):
        assert key in scores


def test_aggregate_macro_and_micro():
    rows = [
        {"status": "evaluated", "group": "a", **metrics.evaluate_pair("abcd", "abxd")},
        {"status": "evaluated", "group": "a", **metrics.evaluate_pair("abcd", "abcd")},
        {"status": "missing_ground_truth", "group": "a"},
    ]
    summary = metrics.aggregate(rows)
    assert summary["counts"]["evaluated"] == 2
    assert summary["counts"]["missing_ground_truth"] == 1
    assert summary["overall"]["macro"]["cer"] == pytest.approx(0.125)
    # micro: (1 + 0) / (4 + 4)
    assert summary["overall"]["micro"]["cer"] == pytest.approx(0.125)
    assert summary["overall"]["macro"]["exact_match"] == pytest.approx(0.5)


def test_aggregate_groups():
    rows = [
        {"status": "evaluated", "group": "scattered", **metrics.evaluate_pair("ab", "ab")},
        {"status": "evaluated", "group": "overlap", **metrics.evaluate_pair("ab", "ax")},
    ]
    summary = metrics.aggregate(rows)
    assert summary["overall"]["count"] == 2
    assert summary["groups"]["scattered"]["count"] == 1
    assert summary["groups"]["overlap"]["count"] == 1
    assert summary["groups"]["scattered"]["macro"]["cer"] == 0.0
    assert summary["groups"]["overlap"]["macro"]["cer"] == pytest.approx(0.5)
