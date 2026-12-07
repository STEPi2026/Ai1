"""Service-oriented OCR metrics for AI① (2026-12-07).

Reads the existing GT and Gemini/Google OCR files only. No API calls.

Adds, on top of the page-level CER/WER baseline:
- notation-normalized CER (Greek symbols, fractions, spaces, line breaks)
- cosmetic vs math-semantic edit counts
- question-level and math-expression-level CER
- structural linkage checks (question order, options, solution placement)
- WER tokenization diagnostics
- improvement simulation (normalization, block reordering)
- Gemini vs Google Vision on the overlapping images
"""
from __future__ import annotations

import csv
import difflib
import json
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import metrics  # noqa: E402

OUT = ROOT / "reports" / "service_metrics_20261207"
GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "theta": "θ",
    "lambda": "λ", "mu": "μ", "sigma": "σ", "phi": "φ", "omega": "ω", "pi": "π",
}
KOREAN_GREEK = {
    "알파": "α", "베타": "β", "감마": "γ", "델타": "δ", "세타": "θ",
    "파이": "π", "람다": "λ", "시그마": "σ", "오메가": "ω",
}
FUNCS = ("cos", "sin", "tan", "log", "ln", "lim")
MATH_MARK = re.compile(r"(=|\^|√|∫|Σ|→|⇒|cos|sin|tan|log|ln|lim|[+\-*/])")
QSTART = re.compile(r"^\s*(\d{1,2})\.\s*")
OPTION = re.compile(r"[①②③④⑤]")


def canonicalize(text: str | None) -> str:
    """Semantics-preserving notation normalization (not a GT rewrite)."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch for ch in s if ch not in "\u200b\u200c\u200d\ufeff")
    sup = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
    sub = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
    s = re.sub(r"([A-Za-z0-9\)])([⁰¹²³⁴⁵⁶⁷⁸⁹]+)",
               lambda m: m.group(1) + "^" + m.group(2).translate(sup), s)
    s = re.sub(r"([A-Za-z0-9\)])([₀₁₂₃₄₅₆₇₈₉]+)",
               lambda m: m.group(1) + "_" + m.group(2).translate(sub), s)
    s = unicodedata.normalize("NFKC", s)
    for a, b in {"−": "-", "–": "-", "—": "-", "＋": "+", "×": "*", "·": "*", "⋅": "*"}.items():
        s = s.replace(a, b)
    s = re.sub(r"\\frac\{([^{}]*)\}\{([^{}]*)\}", r"(\1)/(\2)", s)
    s = re.sub(r"\\sqrt\{([^{}]*)\}", r"√(\1)", s)
    for a, b in {"\\pi": "π", "\\theta": "θ", "\\alpha": "α", "\\beta": "β",
                 "\\gamma": "γ", "\\delta": "δ", "\\lambda": "λ", "\\mu": "μ",
                 "\\sigma": "σ", "\\phi": "φ", "\\omega": "ω"}.items():
        s = s.replace(a, b)
    s = s.replace("\\left", "").replace("\\right", "")
    s = re.sub(r"∫\s*\(\s*from\s+([^)]+?)\s+to\s+([^)]+?)\s*\)", r"∫_\1^\2", s)
    s = re.sub(r"∫\s*\(([^()]*)\)\s*\(([^()]*)\)", r"∫_\1^\2", s)
    s = re.sub(r"∫_\{([^}]*)\}\^\{([^}]*)\}", r"∫_\1^\2", s)
    s = re.sub(r"_\{([^}]*)\}", r"_\1", s)
    s = re.sub(r"\^\{([^}]*)\}", r"^\1", s)
    s = re.sub(r"lim_\(([^)]*)\)", r"lim_\1", s)
    for a, b in KOREAN_GREEK.items():
        s = s.replace(a, b)
    for a, b in GREEK.items():
        s = re.sub(r"(?<![A-Za-z])" + a + r"(?![A-Za-z])", b, s, flags=re.I)
    for a in FUNCS:
        s = re.sub(r"(?<![A-Za-z])" + a + r"(?![A-Za-z])", a, s, flags=re.I)
    s = s.replace("angle", "∠").replace("triangle", "△").replace("벡터", "")
    s = re.sub(r"\bvector\b", "", s)
    s = re.sub(r"\bdot\b", "*", s)
    s = s.replace("->", "→").replace("=>", "⇒")
    s = re.sub(r"√\(([^()+\-*/= ]+)\)", r"√\1", s)
    # cosmetic parentheses: 3(√5) -> 3√5, (√7)/(4) -> √7/4, ∫_(1/2)^4 -> ∫_1/2^4
    s = re.sub(r"(\d)\((√[^()]+|π|θ|[A-Za-z])\)", r"\1\2", s)
    s = re.sub(r"\((√[^()]+|[A-Za-z0-9πθ]+)\)/\(([A-Za-z0-9πθ]+)\)", r"\1/\2", s)
    s = re.sub(r"∫_\(([^()]*)\)\^\(([^()]*)\)", r"∫_\1^\2", s)
    s = re.sub(r"\[\d+점\]", "", s)
    s = s.replace("小", "작").replace("大", "대")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\s*([=+\-*/^<>≤≥])\s*", r"\1", s)
    return s.strip()


def canon_metrics(gt: str, ocr: str) -> dict:
    return metrics.evaluate_pair(canonicalize(gt), canonicalize(ocr))


def edit_ops(a: list[str], b: list[str]) -> int:
    sm = difflib.SequenceMatcher(None, a, b)
    total = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        total += max(i2 - i1, j2 - j1)
    return total


def classify_ops(gt: str, ocr: str) -> dict:
    gt_tok = metrics.prepare_text(gt).split()
    ocr_tok = metrics.prepare_text(ocr).split()
    gt_c = canonicalize(gt).split()
    ocr_c = canonicalize(ocr).split()
    raw_ops = edit_ops(gt_tok, ocr_tok)
    canon_ops = edit_ops(gt_c, ocr_c)
    cosmetic = max(0, raw_ops - canon_ops)
    kinds = {"numeric": 0, "operator": 0, "function": 0, "symbol": 0, "text": 0}
    sm = difflib.SequenceMatcher(None, gt_c, ocr_c)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace":
            for a, b in zip(gt_c[i1:i2], ocr_c[j1:j2]):
                if a == b:
                    continue
                if any(f in a.lower() or f in b.lower() for f in FUNCS) and a.lower() != b.lower():
                    kinds["function"] += 1
                elif re.search(r"\d", a + b):
                    kinds["numeric"] += 1
                elif re.search(r"[+\-*/^=<>≤≥]", a + b):
                    kinds["operator"] += 1
                elif re.search(r"[α-ωΑ-Ω√∫Σ∠πθ]", a + b):
                    kinds["symbol"] += 1
                else:
                    kinds["text"] += 1
            kinds["text"] += abs((i2 - i1) - (j2 - j1))
        else:
            for tok in (gt_c[i1:i2] or ocr_c[j1:j2]):
                if any(f in tok.lower() for f in FUNCS):
                    kinds["function"] += 1
                elif re.search(r"\d", tok):
                    kinds["numeric"] += 1
                elif re.search(r"[+\-*/^=<>≤≥]", tok):
                    kinds["operator"] += 1
                elif re.search(r"[α-ωΑ-Ω√∫Σ∠πθ]", tok):
                    kinds["symbol"] += 1
                else:
                    kinds["text"] += 1
    return {
        "raw_token_ops": raw_ops,
        "canonical_token_ops": canon_ops,
        "cosmetic_ops": cosmetic,
        "semantic_ops": canon_ops,
        "kinds": kinds,
    }


def split_questions(text: str) -> list[dict]:
    blocks: list[dict] = []
    cur = {"no": None, "lines": []}
    for line in text.splitlines():
        m = QSTART.match(line)
        if m:
            if cur["lines"]:
                blocks.append(cur)
            cur = {"no": int(m.group(1)), "lines": [line]}
        else:
            cur["lines"].append(line)
    if cur["lines"]:
        blocks.append(cur)
    return blocks


def numbered_blocks(text: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for b in split_questions(text):
        if b["no"] is not None and b["no"] not in out:
            out[b["no"]] = "\n".join(b["lines"])
    return out


def math_lines(text: str) -> str:
    out = []
    for line in text.splitlines():
        if MATH_MARK.search(line) and re.search(r"[0-9A-Za-zα-ωθπ]", line):
            # drop pure option rows (① 1 ② 2 ...) without expression markers
            if OPTION.search(line) and not re.search(r"(=|\^|√|∫|Σ|cos|sin|tan|log|ln|lim)", line):
                continue
            out.append(line)
    return "\n".join(out)


MATH_TOKEN = re.compile(
    r"\d+(?:\.\d+)?|[A-Za-z]+|[α-ωΑ-Ωπθ]|\^|_|[+\-*/=<>≤≥()\[\]{}√∫Σ∠]"
)


def math_token_error(gt: str, ocr: str) -> dict:
    """Token-level error over math atoms only (ignores Korean prose)."""
    g = MATH_TOKEN.findall(canonicalize(gt))
    o = MATH_TOKEN.findall(canonicalize(ocr))
    if not g:
        return {"ter": None, "ref_tokens": 0, "edits": 0}
    ed = edit_ops(g, o)
    return {"ter": ed / len(g), "ref_tokens": len(g), "edits": ed}


def _bag_f1(g: list[str], o: list[str]) -> dict:
    from collections import Counter
    cg, co = Counter(g), Counter(o)
    tp = sum((cg & co).values())
    p = tp / sum(co.values()) if co else None
    r = tp / sum(cg.values()) if cg else None
    f = (2 * p * r / (p + r)) if p is not None and r is not None and (p + r) else None
    return {"precision": p, "recall": r, "f1": f, "tp": tp,
            "gt": sum(cg.values()), "ocr": sum(co.values())}


def atom_metrics(gt: str, ocr: str) -> dict:
    """Numeric / function / operator bag F1 (order-insensitive)."""
    cg, co = canonicalize(gt), canonicalize(ocr)
    nums = r"[+-]?\d+(?:\.\d+)?"
    funcs = r"(?<![A-Za-z])(?:cos|sin|tan|log|ln|lim)(?![A-Za-z])"
    ops = r"[=+\-*/^<>≤≥]"
    return {
        "numeric": _bag_f1(re.findall(nums, cg), re.findall(nums, co)),
        "function": _bag_f1(re.findall(funcs, cg), re.findall(funcs, co)),
        "operator": _bag_f1(re.findall(ops, cg), re.findall(ops, co)),
    }


def diff_examples(gt: str, ocr: str, limit: int = 6) -> list[dict]:
    gt_c, ocr_c = canonicalize(gt).split(), canonicalize(ocr).split()
    sm = difflib.SequenceMatcher(None, gt_c, ocr_c)
    out = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace":
            continue
        for a, b in zip(gt_c[i1:i2], ocr_c[j1:j2]):
            if a == b:
                continue
            if any(f in a.lower() or f in b.lower() for f in FUNCS) and a.lower() != b.lower():
                kind = "function"
            elif re.search(r"\d", a + b):
                kind = "numeric"
            elif re.search(r"[+\-*/^=<>≤≥]", a + b):
                kind = "operator"
            elif re.search(r"[α-ωΑ-Ω√∫Σ∠πθ]", a + b):
                kind = "symbol"
            else:
                kind = "text"
            out.append({"kind": kind, "gt": a, "ocr": b})
            if len(out) >= limit:
                return out
    return out


def structural(text: str, gt_text: str | None = None) -> dict:
    blocks = split_questions(text)
    gt_blocks = numbered_blocks(gt_text) if gt_text else {}
    gt_order = [b["no"] for b in split_questions(gt_text) if b["no"] is not None] if gt_text else []
    nums = [b["no"] for b in blocks if b["no"] is not None]
    order_mismatch = 1 if gt_order and nums != gt_order else 0
    opt_mismatch = 0
    opt_missing = 0
    interleave = 0
    cross = 0
    for b in blocks:
        if b["no"] is None:
            continue
        body = "\n".join(b["lines"][1:])
        opts = [i for i, l in enumerate(body.splitlines()) if OPTION.search(l)]
        eqs = [i for i, l in enumerate(body.splitlines()) if "=" in l]
        ocr_inter = False
        if opts:
            first, last = min(opts), max(opts)
            ocr_inter = any(first < e < last for e in eqs)
        gt_body = gt_blocks.get(b["no"], "")
        gt_lines = gt_body.splitlines()[1:]
        gt_opts = [i for i, l in enumerate(gt_lines) if OPTION.search(l)]
        gt_eqs = [i for i, l in enumerate(gt_lines) if "=" in l]
        gt_inter = False
        if gt_opts:
            gf, gl = min(gt_opts), max(gt_opts)
            gt_inter = any(gf < e < gl for e in gt_eqs)
        if ocr_inter and not gt_inter:
            interleave += 1
        if any(QSTART.match(l) for l in body.splitlines()):
            cross += 1
        gt_opts_n = len(set(OPTION.findall(gt_body)))
        ocr_opts_n = len(set(OPTION.findall(body)))
        if gt_opts_n and gt_opts_n != ocr_opts_n:
            opt_mismatch += 1
            opt_missing += max(0, gt_opts_n - ocr_opts_n)
    return {"questions": len(nums), "order_mismatch": order_mismatch,
            "option_mismatches": opt_mismatch, "options_missing": opt_missing,
            "solution_option_interleave": interleave, "nested_question_lines": cross}


def label_recall(gt: str, ocr: str) -> float | None:
    pat = re.compile(r"(?<![A-Za-z])([A-Za-zα-ωΑ-Ωπθ∠△])(?![A-Za-z])")
    g = set(pat.findall(gt))
    if not g:
        return None
    o = set(pat.findall(ocr))
    return len(g & o) / len(g)


def load_text(path: Path) -> str:
    d = json.loads(path.read_text(encoding="utf-8"))
    return d.get("raw_text") or d.get("full_text") or ""


def main() -> None:
    rows_in = list(csv.DictReader((ROOT / "manifest.csv").open(encoding="utf-8-sig")))
    per_image = []
    for row in rows_in:
        gt = (ROOT / row["ground_truth"]).read_text(encoding="utf-8")
        gem = load_text(ROOT / row["ocr_result"])
        base = metrics.evaluate_pair(gt, gem)
        canon = canon_metrics(gt, gem)
        cls = classify_ops(gt, gem)
        gq, oq = numbered_blocks(gt), numbered_blocks(gem)
        shared = sorted(set(gq) & set(oq))
        q_cers = {str(n): canon_metrics(gq[n], oq[n])["cer"] for n in shared}
        q_weight = sum(len(canonicalize(gq[n])) for n in shared)
        q_edit = sum(
            metrics.levenshtein_distance(canonicalize(gq[n]), canonicalize(oq[n]))
            for n in shared
        ) if shared else 0
        exp = canon_metrics(math_lines(gt), math_lines(gem))
        mte = math_token_error(gt, gem)
        atom = atom_metrics(gt, gem)
        ex = diff_examples(gt, gem)
        st = structural(gem, gt)
        per_image.append({
            "image": row["image"],
            "baseline": {k: base[k] for k in ("cer", "cer_no_space", "wer", "exact_match")},
            "canonical": {k: canon[k] for k in ("cer", "cer_no_space", "wer")},
            "edits": cls,
            "questions": {
                "gt": len(gq), "ocr": len(oq), "matched": len(shared),
                "missing": sorted(set(gq) - set(oq)), "extra": sorted(set(oq) - set(gq)),
                "weighted_canonical_cer": (q_edit / q_weight) if q_weight else None,
                "q_edit": q_edit, "q_weight": q_weight,
                "per_question_canonical_cer": q_cers,
            },
            "expression": {"cer": exp["cer"], "cer_no_space": exp["cer_no_space"],
                           "wer": exp["wer"]},
            "math_token": mte,
            "atoms": atom,
            "semantic_examples": ex,
            "structure": st,
            "label_recall": label_recall(gt, gem),
        })

    def agg(key: str, field: str) -> float:
        vals = [r[key][field] for r in per_image if r[key].get(field) is not None]
        return sum(vals) / len(vals) if vals else 0.0

    baseline = {f: agg("baseline", f) for f in ("cer", "cer_no_space", "wer", "exact_match")}
    canonical = {f: agg("canonical", f) for f in ("cer", "cer_no_space", "wer")}

    # improvement simulation: reorder OCR question blocks by number
    reorder_map = {}
    for row in rows_in:
        gt = (ROOT / row["ground_truth"]).read_text(encoding="utf-8")
        gem = load_text(ROOT / row["ocr_result"])
        blocks = split_questions(gem)
        pre = [b for b in blocks if b["no"] is None]
        num = sorted([b for b in blocks if b["no"] is not None], key=lambda b: b["no"])
        new = "\n".join("\n".join(b["lines"]) for b in pre + num)
        reorder_map[row["image"]] = canon_metrics(gt, new)
    for r in per_image:
        r["reorder_canonical"] = {
            f: reorder_map[r["image"]][f] for f in ("cer", "cer_no_space", "wer")
        }
    reorder = {
        f: sum(reorder_map[r["image"]][f] for r in per_image) / len(per_image)
        for f in ("cer", "cer_no_space", "wer")
    }

    # WER diagnostics on a representative image
    sample = per_image[0]
    row0 = rows_in[0]
    gt0 = (ROOT / row0["ground_truth"]).read_text(encoding="utf-8")
    ocr0 = load_text(ROOT / row0["ocr_result"])
    wer_linebreak = metrics.wer(metrics.prepare_text(gt0),
                               metrics.prepare_text(ocr0.replace("\n", " ")))
    wer_canon = metrics.wer(canonicalize(gt0), canonicalize(ocr0))
    tokens = {
        "gt_raw": len(metrics.prepare_text(gt0).split()),
        "ocr_raw": len(metrics.prepare_text(ocr0).split()),
        "gt_canon": len(canonicalize(gt0).split()),
        "ocr_canon": len(canonicalize(ocr0).split()),
        "wer_raw": metrics.wer(metrics.prepare_text(gt0), metrics.prepare_text(ocr0)),
        "wer_linebreak_only": wer_linebreak,
        "wer_canon": wer_canon,
    }

    # Gemini vs Google on overlapping images (JPG, PNG)
    google_cmp = []
    for row in rows_in:
        gpath = ROOT / "ocr_results" / f"{Path(row['image']).stem}.json"
        if not gpath.exists():
            continue
        gt = (ROOT / row["ground_truth"]).read_text(encoding="utf-8")
        gem = load_text(ROOT / row["ocr_result"])
        goog = load_text(gpath)
        gb = metrics.evaluate_pair(gt, goog)
        gc = canon_metrics(gt, goog)
        google_cmp.append({
            "image": row["image"],
            "gemini": {"cer": per_image[[r["image"] for r in per_image].index(row["image"])]["baseline"]["cer"],
                       "canonical_cer": per_image[[r["image"] for r in per_image].index(row["image"])]["canonical"]["cer"]},
            "google": {"cer": gb["cer"], "canonical_cer": gc["cer"]},
        })

    q_edit_total = sum(r["questions"]["q_edit"] for r in per_image)
    q_weight_total = sum(r["questions"]["q_weight"] for r in per_image)
    q_all = [v for r in per_image for v in r["questions"]["per_question_canonical_cer"].values()]
    q_dist = {
        "le_0.10": sum(1 for v in q_all if v <= 0.10),
        "le_0.20": sum(1 for v in q_all if v <= 0.20),
        "gt_0.20": sum(1 for v in q_all if v > 0.20),
        "total": len(q_all),
    }
    expr_macro = sum(r["expression"]["cer"] for r in per_image) / len(per_image)
    mte_vals = [r["math_token"]["ter"] for r in per_image if r["math_token"]["ter"] is not None]
    mte_macro = sum(mte_vals) / len(mte_vals) if mte_vals else None
    mte_edits = sum(r["math_token"]["edits"] for r in per_image)
    mte_refs = sum(r["math_token"]["ref_tokens"] for r in per_image)
    mte_micro = mte_edits / mte_refs if mte_refs else None

    atom_summary = {}
    for kind in ("numeric", "function", "operator"):
        vals = [r["atoms"][kind]["f1"] for r in per_image if r["atoms"][kind]["f1"] is not None]
        tp = sum(r["atoms"][kind]["tp"] for r in per_image)
        gt_n = sum(r["atoms"][kind]["gt"] for r in per_image)
        ocr_n = sum(r["atoms"][kind]["ocr"] for r in per_image)
        p = tp / ocr_n if ocr_n else None
        rc = tp / gt_n if gt_n else None
        f = (2 * p * rc / (p + rc)) if p and rc else None
        atom_summary[kind] = {
            "macro_f1": (sum(vals) / len(vals)) if vals else None,
            "micro_precision": p, "micro_recall": rc, "micro_f1": f,
            "gt_tokens": gt_n, "ocr_tokens": ocr_n, "tp": tp,
        }

    report = {
        "run": "2026-12-07",
        "api_calls": 0,
        "images": len(per_image),
        "summary": {
            "baseline": baseline,
            "canonical": canonical,
            "reordered_canonical": reorder,
            "cosmetic_ops": sum(r["edits"]["cosmetic_ops"] for r in per_image),
            "semantic_ops": sum(r["edits"]["semantic_ops"] for r in per_image),
            "semantic_kinds": {k: sum(r["edits"]["kinds"][k] for r in per_image)
                               for k in ("numeric", "operator", "function", "symbol", "text")},
            "questions_total": sum(r["questions"]["gt"] for r in per_image),
            "questions_matched": sum(r["questions"]["matched"] for r in per_image),
            "question_weighted_canonical_cer": (q_edit_total / q_weight_total) if q_weight_total else None,
            "question_cer_distribution": q_dist,
            "expression_macro_cer": expr_macro,
            "math_token_error_macro": mte_macro,
            "math_token_error_micro": mte_micro,
            "atom_f1": atom_summary,
            "structure": {
                "order_mismatch": sum(r["structure"]["order_mismatch"] for r in per_image),
                "option_mismatches": sum(r["structure"]["option_mismatches"] for r in per_image),
                "options_missing": sum(r["structure"]["options_missing"] for r in per_image),
                "solution_option_interleave": sum(r["structure"]["solution_option_interleave"] for r in per_image),
                "nested_question_lines": sum(r["structure"]["nested_question_lines"] for r in per_image),
            },
        },
        "wer_diagnostics": tokens,
        "google_comparison": google_cmp,
        "images_detail": per_image,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = ["# AI① OCR 서비스 지표 분석 (2026-12-07)", "",
             "API 호출 0회. 기존 GT/OCR 파일만 사용.", "",
             "## 요약", "",
             "| 지표 | baseline | 표기 정규화 | 정규화+문항 재정렬 |",
             "|---|---|---|---|",
             f"| macro CER | {baseline['cer']:.4f} | {canonical['cer']:.4f} | {reorder['cer']:.4f} |",
             f"| macro CER(NS) | {baseline['cer_no_space']:.4f} | {canonical['cer_no_space']:.4f} | {reorder['cer_no_space']:.4f} |",
             f"| macro WER | {baseline['wer']:.4f} | {canonical['wer']:.4f} | {reorder['wer']:.4f} |",
             "",
             f"- 표기 차이(cosmetic) 편집: {report['summary']['cosmetic_ops']}",
             f"- 의미 차이(semantic) 편집: {report['summary']['semantic_ops']}",
             f"- semantic 종류: {report['summary']['semantic_kinds']}",
             f"- 문항: {report['summary']['questions_matched']}/{report['summary']['questions_total']} 매칭",
             f"- 문항 weighted canonical CER: {report['summary']['question_weighted_canonical_cer']:.4f}",
             f"- 문항 CER 분포: {report['summary']['question_cer_distribution']}",
             f"- 수식 라인 macro CER: {report['summary']['expression_macro_cer']:.4f}",
             f"- 수식 토큰 순서 오류율(MTER, 참고): macro {report['summary']['math_token_error_macro']:.4f}, micro {report['summary']['math_token_error_micro']:.4f}",
             "- 수식 요소 F1(micro): " + ", ".join(
                 f"{k} {v['micro_f1']:.4f} (P {v['micro_precision']:.4f}, R {v['micro_recall']:.4f})"
                 for k, v in report["summary"]["atom_f1"].items()),
             f"- 구조: {report['summary']['structure']}",
             "",
             "## WER 토큰화 진단 (첫 이미지)", "",
             f"- raw WER {tokens['wer_raw']:.4f} / 줄바꿈만 제거 {tokens['wer_linebreak_only']:.4f} / 표기 정규화 {tokens['wer_canon']:.4f}",
             f"- 토큰 수 raw {tokens['gt_raw']}→{tokens['ocr_raw']}, canonical {tokens['gt_canon']}→{tokens['ocr_canon']}",
             "",
             "## Gemini vs Google (중복 2장)", ""]
    for g in google_cmp:
        lines.append(f"- {g['image']}: Gemini CER {g['gemini']['cer']:.4f} (canon {g['gemini']['canonical_cer']:.4f}) / Google CER {g['google']['cer']:.4f} (canon {g['google']['canonical_cer']:.4f})")
    lines += ["", "## 이미지별", "",
              "| image | CER | CER(NS) | WER | canon CER | canon WER | reorder CER | semantic | cosmetic | q-match | MTER |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in per_image:
        lines.append("| {img} | {b:.4f} | {bn:.4f} | {bw:.4f} | {c:.4f} | {cw:.4f} | {rc:.4f} | {s} | {co} | {qm}/{qt} | {m:.4f} |".format(
            img=r["image"], b=r["baseline"]["cer"], bn=r["baseline"]["cer_no_space"],
            bw=r["baseline"]["wer"], c=r["canonical"]["cer"], cw=r["canonical"]["wer"],
            rc=r["reorder_canonical"]["cer"], s=r["edits"]["semantic_ops"],
            co=r["edits"]["cosmetic_ops"], qm=r["questions"]["matched"],
            qt=r["questions"]["gt"], m=r["math_token"]["ter"] or 0.0))
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("report:", OUT)


if __name__ == "__main__":
    main()
