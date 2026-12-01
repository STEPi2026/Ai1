"""실제 문제집 사진 OCR 평가 하네스 — CER / WER / Exact Match.

중요
    이 스크립트는 **OCR provider를 호출하지 않는다.** Google Vision·Mathpix·
    HTTP 요청·API 원장 접근이 전혀 없다. OCR 결과는 이미 만들어진 JSON/TXT를
    읽기만 한다.

입력
    ocr실물/manifest.csv            이미지 ↔ 정답 ↔ OCR 결과 ↔ 그룹
    ocr실물/ground_truth/<stem>.txt  사람이 작성한 정답 텍스트 (UTF-8)
    ocr실물/ocr_results/<stem>.json  OCR 결과. 아래 형식을 자동 인식한다.
        - 앱 /ocr 응답:        {"raw_text": "...", "raw_lines": [...]}
        - eval Vision 어댑터:  {"full_text": "...", "lines": [...]}
        - 단순 JSON:           {"text": "..."} / {"ocr_text": "..."}
        - 원문 텍스트:         <stem>.txt

출력
    ocr실물/reports/<timestamp>/report.json
    ocr실물/reports/<timestamp>/per_image.csv
    ocr실물/reports/<timestamp>/report.md

사용
    python ocr실물/evaluate_ocr.py --init       # 폴더·manifest·GT 빈 파일 생성
    python ocr실물/evaluate_ocr.py --demo       # 합성 데이터로 지표 자체 점검
    python ocr실물/evaluate_ocr.py              # 실제 평가
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import metrics  # noqa: E402  (스크립트 실행 시 같은 폴더)

DEFAULT_IMAGES_DIR = ROOT
DEFAULT_GROUND_TRUTH_DIR = ROOT / "ground_truth"
DEFAULT_OCR_RESULTS_DIR = ROOT / "ocr_results"
DEFAULT_REPORT_DIR = ROOT / "reports"
DEFAULT_MANIFEST = ROOT / "manifest.csv"

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
MANIFEST_COLUMNS = ["image", "group", "ground_truth", "ocr_result", "note"]
REPORT_VERSION = 1

#: 정답 초안의 판독 불가/잘림/덧씀 표시. 평가에서는 기본적으로 제거한다.
MARKER_PATTERN = re.compile(r"\[(?:판독불가|잘림|덧씀:[^\]]*)\]")

_GT_README = """# Ground Truth 작성 규칙

- 파일명은 이미지와 같은 stem + `.txt` (예: `KakaoTalk_...jpg` → `KakaoTalk_....txt`)
- UTF-8, **보이는 줄 단위**로 작성한다.
- 수식은 OCR 결과와 같은 표기(일반 텍스트)로 적는다. LaTeX로 바꾸지 않는다.
- 빈 줄은 평가에서 무시된다.
- 이미지에 문제와 풀이가 함께 있으면 **둘 다** 적는다.
- 파일이 비어 있으면 평가에서 `empty_ground_truth`로 표시된다.
"""

_OCR_README = """# OCR 결과 넣는 방법

이 폴더에는 **이미 승인된 OCR 실행 결과**를 저장한다. 이 하네스는 API를 호출하지 않는다.

파일명은 이미지와 같은 stem + `.json` 또는 `.txt`.

## 1) 앱 `/ocr` 응답 JSON

```json
{
  "raw_text": "2x+3=7\\nx=2",
  "raw_lines": [{"text": "2x+3=7"}, {"text": "x=2"}]
}
```

`raw_text`가 있으면 그것을 쓰고, 없으면 `raw_lines[].text`를 줄 단위로 합친다.

## 2) `eval/google_vision_probe.py` 결과 JSON

`full_text` 필드를 읽는다. probe 결과 파일을 그대로 복사해도 된다.

## 3) 단순 JSON / 텍스트

```json
{"text": "2x+3=7\\nx=2"}
```

또는 `<stem>.txt`에 OCR 원문을 그대로 저장한다.
"""


# ---------------------------------------------------------------------------
# 파일 탐색·로더
# ---------------------------------------------------------------------------

def image_files(directory: Path) -> list[Path]:
    """디렉터리의 이미지 파일을 이름순으로 반환한다(하위 폴더는 보지 않는다)."""
    if not directory.is_dir():
        return []
    files = [
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() in IMAGE_SUFFIXES
        and not path.name.startswith(".")
    ]
    return sorted(files, key=lambda path: path.name)


def _extract_text(data) -> str:
    """OCR 결과 JSON에서 원문 텍스트를 보수적으로 추출한다."""
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        parts = []
        for item in data:
            text = _extract_text(item)
            if text.strip():
                parts.append(text)
        return "\n".join(parts)
    if not isinstance(data, dict):
        return ""

    for key in ("raw_text", "full_text", "ocr_text", "text"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value

    for key in ("raw_lines", "lines"):
        value = data.get(key)
        if isinstance(value, list):
            parts = []
            for line in value:
                if isinstance(line, str):
                    parts.append(line)
                elif isinstance(line, dict):
                    text = line.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            if any(part.strip() for part in parts):
                return "\n".join(parts)

    for key in ("result", "response", "data", "ocr"):
        if key in data:
            text = _extract_text(data[key])
            if text.strip():
                return text

    # structured 응답(problem + solution_steps)도 평가할 수 있게 한다.
    parts = []
    problem = data.get("problem")
    if isinstance(problem, dict) and isinstance(problem.get("text"), str):
        parts.append(problem["text"])
    steps = data.get("solution_steps") or data.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("text"), str):
                parts.append(step["text"])
    return "\n".join(parts)


def load_ocr_text(path: Path) -> str:
    """OCR 결과 파일을 읽어 원문 텍스트를 반환한다."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        text = _extract_text(data)
    elif suffix == ".jsonl":
        parts = []
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                parts.append(line)
                continue
            extracted = _extract_text(data)
            if extracted.strip():
                parts.append(extracted)
        text = "\n".join(parts)
    else:
        text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        raise ValueError("OCR 결과 텍스트가 비어 있습니다")
    return text


def load_ground_truth(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        raise ValueError("정답 텍스트가 비어 있습니다")
    return text


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------

def _portable(path: Path, root: Path) -> str:
    """manifest에 넣을 상대 경로(가능하면)."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _resolve(base: Path, value: str) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _default_ground_truth(gt_dir: Path, image: Path) -> Path:
    return gt_dir / (image.stem + ".txt")


def _default_ocr_result(ocr_dir: Path, image: Path) -> Path:
    return ocr_dir / (image.stem + ".json")


def default_rows(images: list[Path], root: Path, gt_dir: Path, ocr_dir: Path) -> list[dict]:
    """manifest 기본 행. 5+5 구성은 파일명 순서로 임시 배정한다."""
    total = len(images)
    split = (total + 1) // 2 if total else 0
    rows = []
    for index, image in enumerate(images):
        group = "scattered" if index < split else "overlap"
        rows.append(
            {
                "image": image.name,
                "group": group,
                "ground_truth": _portable(_default_ground_truth(gt_dir, image), root),
                "ocr_result": _portable(_default_ocr_result(ocr_dir, image), root),
                "note": "group은 파일명 순서로 임시 지정; 실제 구성과 다르면 수정",
            }
        )
    return rows


def write_manifest(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in MANIFEST_COLUMNS})


def read_manifest(path: Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for raw in csv.DictReader(handle):
            row = {
                (key or "").strip(): (value or "").strip()
                for key, value in raw.items()
            }
            if row.get("image"):
                rows.append(row)
    return rows


def _write_if_absent(path: Path, text: str) -> None:
    if not path.exists():
        path.write_text(text, encoding="utf-8")


def init_workspace(
    root: Path,
    images_dir: Path,
    gt_dir: Path,
    ocr_dir: Path,
    report_dir: Path,
    manifest_path: Path,
    *,
    force: bool = False,
    create_gt_templates: bool = True,
) -> list[dict]:
    for directory in (gt_dir, ocr_dir, report_dir):
        directory.mkdir(parents=True, exist_ok=True)

    images = image_files(images_dir)
    rows = default_rows(images, root, gt_dir, ocr_dir)

    if manifest_path.exists() and not force:
        print(f"[skip] manifest가 이미 있습니다: {manifest_path}")
        rows = read_manifest(manifest_path)
    else:
        write_manifest(manifest_path, rows)
        print(f"[ok] manifest: {manifest_path} ({len(rows)}행)")

    _write_if_absent(gt_dir / "README.md", _GT_README)
    _write_if_absent(ocr_dir / "README.md", _OCR_README)

    created = 0
    if create_gt_templates:
        for image in images:
            template = _default_ground_truth(gt_dir, image)
            if not template.exists():
                template.write_text("", encoding="utf-8")
                created += 1
    print(f"[ok] GT 템플릿: {created}개 생성 (기존 파일은 건드리지 않음)")
    print(f"[info] 이미지 {len(images)}장 · GT 폴더 {gt_dir} · OCR 결과 폴더 {ocr_dir}")
    print("[next] ground_truth/*.txt 를 채우고, 승인된 OCR 결과를 ocr_results/에 저장하세요.")
    return rows


# ---------------------------------------------------------------------------
# 평가
# ---------------------------------------------------------------------------

def load_rows(
    *,
    root: Path,
    images_dir: Path,
    gt_dir: Path,
    ocr_dir: Path,
    manifest_path: Path,
) -> list[dict]:
    images = image_files(images_dir)
    if manifest_path.exists():
        rows = read_manifest(manifest_path)
    else:
        rows = default_rows(images, root, gt_dir, ocr_dir)
        print(f"[warn] manifest가 없어 기본값을 사용합니다: {manifest_path}")

    known = {Path(row["image"]).name for row in rows}
    for image in images:
        if image.name not in known:
            rows.append(
                {
                    "image": image.name,
                    "group": "unassigned",
                    "ground_truth": _portable(_default_ground_truth(gt_dir, image), root),
                    "ocr_result": _portable(_default_ocr_result(ocr_dir, image), root),
                    "note": "manifest에 없어 자동 추가",
                }
            )
    return rows


def _inspect_ground_truth(path: Path) -> tuple[str | None, str | None, str | None]:
    """(상태, 텍스트, 오류메시지) — 정상이면 상태는 None."""
    if not path.is_file():
        return "missing_ground_truth", None, None
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        return "invalid_ground_truth", None, str(exc)
    if not text.strip():
        return "empty_ground_truth", None, "정답 텍스트가 비어 있습니다"
    return None, text, None


def _inspect_ocr_result(path: Path) -> tuple[str | None, str | None, str | None]:
    """(상태, 텍스트, 오류메시지) — 정상이면 상태는 None."""
    if not path.is_file():
        return "missing_ocr_result", None, None
    try:
        return None, load_ocr_text(path), None
    except json.JSONDecodeError as exc:
        return "invalid_ocr_result", None, str(exc)
    except ValueError as exc:
        return "empty_ocr_text", None, str(exc)
    except (OSError, UnicodeError) as exc:
        return "invalid_ocr_result", None, str(exc)


def mask_unreadable_markers(text: str) -> str:
    """정답 초안의 `[판독불가]`·`[잘림]`·`[덧씀: ...]`를 공백으로 바꾼다."""
    return MARKER_PATTERN.sub(" ", text)


def evaluate_rows(
    rows: list[dict],
    *,
    root: Path,
    images_dir: Path,
    gt_dir: Path,
    ocr_dir: Path,
    normalization: str,
    sort_lines: bool,
    mask_markers: bool = True,
) -> list[dict]:
    evaluated = []
    for row in rows:
        image_name = row["image"]
        image_path = _resolve(images_dir, image_name)
        gt_path = (
            _resolve(root, row["ground_truth"])
            if row.get("ground_truth")
            else _default_ground_truth(gt_dir, image_path)
        )
        ocr_path = (
            _resolve(root, row["ocr_result"])
            if row.get("ocr_result")
            else _default_ocr_result(ocr_dir, image_path)
        )

        result = {
            "image": image_name,
            "group": row.get("group") or "unassigned",
            "note": row.get("note") or "",
            "image_path": str(image_path),
            "ground_truth_path": str(gt_path),
            "ocr_result_path": str(ocr_path),
        }

        if not image_path.is_file():
            result["status"] = "missing_image"
            evaluated.append(result)
            continue

        gt_status, ground_truth, gt_error = _inspect_ground_truth(gt_path)
        ocr_status, ocr_text, ocr_error = _inspect_ocr_result(ocr_path)
        issues = [status for status in (gt_status, ocr_status) if status]
        if issues:
            result["status"] = "missing_inputs" if len(issues) > 1 else issues[0]
            result["issues"] = issues
            messages = [message for message in (gt_error, ocr_error) if message]
            if messages:
                result["error"] = "; ".join(messages)
            evaluated.append(result)
            continue

        reference_for_metrics = (
            mask_unreadable_markers(ground_truth) if mask_markers else ground_truth
        )
        hypothesis_for_metrics = (
            mask_unreadable_markers(ocr_text) if mask_markers else ocr_text
        )
        try:
            scores = metrics.evaluate_pair(
                reference_for_metrics,
                hypothesis_for_metrics,
                mode=normalization,
                sort_lines=sort_lines,
            )
        except Exception as exc:  # noqa: BLE001 — 한 장 실패가 전체를 막지 않게
            result["status"] = "error"
            result["error"] = f"{type(exc).__name__}: {exc}"
            evaluated.append(result)
            continue

        result.update(scores)
        result["ground_truth_text"] = ground_truth
        result["ocr_text"] = ocr_text
        result["status"] = "evaluated"
        evaluated.append(result)
    return evaluated


# ---------------------------------------------------------------------------
# 리포트
# ---------------------------------------------------------------------------

def _fmt(value, digits: int = 4) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _pct(value) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.2f}%"


def _cell(value) -> str:
    return str(value).replace("|", "\\|")


def build_report(rows: list[dict], *, args, images_total: int) -> dict:
    summary = metrics.aggregate(rows)
    return {
        "version": REPORT_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "root": str(args.root),
        "settings": {
            "normalization": args.normalization,
            "sort_lines": args.sort_lines,
            "mask_markers": args.mask_markers,
            "images_total": images_total,
        },
        "counts": summary["counts"],
        "summary": summary,
        "images": rows,
        "notes": [
            "CER/WER/EM은 정규화(NFKC + 공백 축약) 후 계산한다.",
            "수식은 공백 차이가 크므로 CER(공백 제외)를 함께 본다.",
            "EM은 공백 포함 완전 일치, EM(공백 제외)는 공백을 무시한 완전 일치다.",
            "macro는 이미지별 평균, micro는 전체 편집 거리 합 / 전체 정답 길이다.",
            "이 하네스는 OCR provider를 호출하지 않는다.",
        ],
    }


def write_reports(report: dict, report_dir: Path) -> dict:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = report_dir / stamp
    suffix = 1
    while out_dir.exists():
        suffix += 1
        out_dir = report_dir / f"{stamp}_{suffix}"
    out_dir.mkdir(parents=True, exist_ok=False)

    json_path = out_dir / "report.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    csv_path = out_dir / "per_image.csv"
    fields = [
        "image",
        "group",
        "status",
        "issues",
        "cer",
        "cer_no_space",
        "wer",
        "exact_match",
        "exact_match_no_space",
        "char_edit_distance",
        "ref_chars",
        "word_edit_distance",
        "ref_words",
        "ground_truth_path",
        "ocr_result_path",
        "note",
        "error",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in report["images"]:
            payload = {}
            for key in fields:
                value = row.get(key, "")
                if isinstance(value, float):
                    value = round(value, 6)
                elif isinstance(value, list):
                    value = ";".join(str(item) for item in value)
                payload[key] = value
            writer.writerow(payload)

    md_path = out_dir / "report.md"
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return {"dir": str(out_dir), "json": str(json_path), "csv": str(csv_path), "md": str(md_path)}


def render_markdown(report: dict) -> str:
    summary = report["summary"]
    overall = summary["overall"]
    macro = overall["macro"]
    micro = overall["micro"]
    lines = [
        "# OCR 텍스트 평가 리포트",
        "",
        f"- 생성: `{report['generated_at']}`",
        f"- 정규화: `{report['settings']['normalization']}`",
        f"- 줄 정렬: `{report['settings']['sort_lines']}`",
        f"- 마커 마스킹: `{report['settings'].get('mask_markers')}`",
        f"- 이미지: {report['settings']['images_total']}장",
        f"- 평가 완료: {overall['count']}장",
        "",
        "## 전체",
        "",
        "| 구분 | CER | CER(공백 제외) | WER | EM | EM(공백 제외) |",
        "|---|---|---|---|---|---|",
        "| macro(이미지 평균) | {} (정확도 {}) | {} (정확도 {}) | {} (정확도 {}) | {} | {} |".format(
            _fmt(macro["cer"]),
            _pct(macro["accuracy_cer"]),
            _fmt(macro["cer_no_space"]),
            _pct(macro["accuracy_cer_no_space"]),
            _fmt(macro["wer"]),
            _pct(macro["accuracy_wer"]),
            _pct(macro["exact_match"]),
            _pct(macro.get("exact_match_no_space")),
        ),
        "| micro(전체 글자/토큰) | {} | {} | {} | {} | {} |".format(
            _fmt(micro["cer"]),
            _fmt(micro["cer_no_space"]),
            _fmt(micro["wer"]),
            _pct(micro["exact_match"]),
            _pct(micro.get("exact_match_no_space")),
        ),
        "",
    ]

    if summary["groups"]:
        lines += [
            "## 그룹별 (macro)",
            "",
            "| 그룹 | 이미지 | CER | CER(공백 제외) | WER | EM |",
            "|---|---|---|---|---|---|",
        ]
        for group, group_summary in summary["groups"].items():
            gm = group_summary["macro"]
            lines.append(
                "| {} | {} | {} | {} | {} | {} |".format(
                    _cell(group),
                    group_summary["count"],
                    _fmt(gm["cer"]),
                    _fmt(gm["cer_no_space"]),
                    _fmt(gm["wer"]),
                    _pct(gm["exact_match"]),
                )
            )
        lines.append("")

    lines += [
        "## 이미지별",
        "",
        "| 이미지 | 그룹 | 상태 | CER | CER(공백 제외) | WER | EM | GT자 | OCR자 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report["images"]:
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                _cell(row["image"]),
                _cell(row["group"]),
                _cell(row["status"]),
                _fmt(row.get("cer")),
                _fmt(row.get("cer_no_space")),
                _fmt(row.get("wer")),
                _pct(row.get("exact_match")),
                row.get("ref_chars", "—"),
                row.get("hyp_chars", "—"),
            )
        )
    lines.append("")

    problems = [row for row in report["images"] if row["status"] != "evaluated"]
    if problems:
        lines += ["## 누락·오류", ""]
        for row in problems:
            issues = row.get("issues") or []
            issue_text = f" ({', '.join(issues)})" if issues else ""
            detail = f" — {row.get('error')}" if row.get("error") else ""
            lines.append(f"- `{row['image']}`: `{row['status']}`{issue_text}{detail}")
        lines.append("")

    evaluated = [row for row in report["images"] if row["status"] == "evaluated"]
    if evaluated:
        lines += ["## 이미지별 OCR/정답 원문", ""]
        for index, row in enumerate(evaluated, 1):
            lines += [
                f"### {index}. {row['image']} ({row['group']})",
                "",
                f"- CER: {_fmt(row.get('cer'))} · CER(공백 제외): {_fmt(row.get('cer_no_space'))}"
                f" · WER: {_fmt(row.get('wer'))} · EM: {_pct(row.get('exact_match'))}",
                "",
                "<details><summary>OCR 텍스트</summary>",
                "",
                "~~~text",
                row.get("ocr_text", ""),
                "~~~",
                "",
                "</details>",
                "",
                "<details><summary>정답 텍스트</summary>",
                "",
                "~~~text",
                row.get("ground_truth_text", ""),
                "~~~",
                "",
                "</details>",
                "",
            ]

    lines += [
        "## 해석",
        "",
        "- CER = 문자 편집 거리 / 정답 문자 수. 0에 가까울수록 좋다.",
        "- WER = 토큰 편집 거리 / 정답 토큰 수. 토큰은 공백 기준이다.",
        "- EM = 정규화 텍스트 완전 일치 비율이다.",
        "- 수식은 공백 표기가 달라도 내용이 같을 수 있으므로 **CER(공백 제외)** 를 함께 본다.",
        "- `accuracy = 1 - error rate` 이며, OCR이 정답보다 훨씬 길면 음수가 될 수 있다.",
        "",
        "> 이 리포트에는 학생 풀이 원문이 포함된다. `ocr실물/reports/` 는 커밋하지 않는다.",
        "",
    ]
    return "\n".join(lines)


def print_summary(report: dict, report_paths: dict | None) -> None:
    summary = report["summary"]
    overall = summary["overall"]
    macro = overall["macro"]
    micro = overall["micro"]
    print()
    print(
        "OCR 텍스트 평가 · 정규화={} · 줄정렬={} · 마커마스킹={} · 이미지 {}장 · 평가 {}장".format(
            report["settings"]["normalization"],
            report["settings"]["sort_lines"],
            report["settings"].get("mask_markers"),
            report["settings"]["images_total"],
            overall["count"],
        )
    )
    if not overall["count"]:
        counts = report["counts"]
        print("평가 가능한 쌍이 없습니다.")
        for key, value in sorted(counts.items()):
            print(f"  - {key}: {value}")
        if counts.get("missing_inputs"):
            print(
                "  - `missing_inputs`는 GT와 OCR 결과가 동시에 없거나 비어 있는 이미지입니다."
                " 표의 상태를 확인하세요."
            )
        print(
            "  → ground_truth/<stem>.txt 와 ocr_results/<stem>.json 을 준비하세요."
        )
        return

    print(
        "전체 macro : CER {} ({}) · CER(NS) {} ({}) · WER {} ({}) · EM {} · EM(NS) {}".format(
            _fmt(macro["cer"]),
            _pct(macro["accuracy_cer"]),
            _fmt(macro["cer_no_space"]),
            _pct(macro["accuracy_cer_no_space"]),
            _fmt(macro["wer"]),
            _pct(macro["accuracy_wer"]),
            _pct(macro["exact_match"]),
            _pct(macro.get("exact_match_no_space")),
        )
    )
    print(
        "전체 micro : CER {} · CER(NS) {} · WER {} · EM {} · EM(NS) {}".format(
            _fmt(micro["cer"]),
            _fmt(micro["cer_no_space"]),
            _fmt(micro["wer"]),
            _pct(micro["exact_match"]),
            _pct(micro.get("exact_match_no_space")),
        )
    )
    print()
    print(
        "{:<38} {:<10} {:<22} {:>8} {:>9} {:>8} {:>6}".format(
            "이미지", "그룹", "상태", "CER", "CER(NS)", "WER", "EM"
        )
    )
    print("-" * 108)
    for row in report["images"]:
        print(
            "{:<38} {:<10} {:<22} {:>8} {:>9} {:>8} {:>6}".format(
                str(row["image"])[:38],
                str(row["group"])[:10],
                str(row["status"])[:22],
                _fmt(row.get("cer")),
                _fmt(row.get("cer_no_space")),
                _fmt(row.get("wer")),
                _pct(row.get("exact_match")),
            )
        )

    if report["summary"]["groups"]:
        print()
        print("그룹별 macro")
        for group, group_summary in report["summary"]["groups"].items():
            group_macro = group_summary["macro"]
            print(
                "  {:<14} n={:<3} CER {} · CER(NS) {} · WER {} · EM {}".format(
                    group,
                    group_summary["count"],
                    _fmt(group_macro["cer"]),
                    _fmt(group_macro["cer_no_space"]),
                    _fmt(group_macro["wer"]),
                    _pct(group_macro["exact_match"]),
                )
            )

    if report_paths:
        print()
        print(f"리포트: {report_paths['dir']}")


# ---------------------------------------------------------------------------
# 데모
# ---------------------------------------------------------------------------

def demo() -> int:
    samples = [
        ("2x+3=7", "2x+3=7", "scattered"),
        ("2x+3=7", "2x+3=1", "scattered"),
        ("x^2-5x+6=0", "x^2 - 5x + 6 = 0", "overlap"),
        ("(x-2)(x-3)=0", "(x-2)(x-3)=0", "overlap"),
        ("학생의 풀이", "학생의풀이", "overlap"),
    ]
    rows = []
    for index, (reference, hypothesis, group) in enumerate(samples, 1):
        scores = metrics.evaluate_pair(reference, hypothesis)
        rows.append(
            {
                "image": f"demo_{index}.jpg",
                "group": group,
                "status": "evaluated",
                **scores,
            }
        )
    summary = metrics.aggregate(rows)
    report = {
        "version": REPORT_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "settings": {"normalization": "nfkc", "sort_lines": False, "mask_markers": True, "images_total": len(rows)},
        "counts": summary["counts"],
        "summary": summary,
        "images": rows,
    }
    print("[demo] 합성 데이터로 지표를 점검합니다. 파일·API 호출 없음.")
    print(
        "[참고] WER은 공백 토큰 기준입니다. 수식 공백이 다르면 1을 넘을 수 있으므로 "
        "CER(공백 제외)를 함께 보세요."
    )
    print_summary(report, None)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _paths_from_args(args) -> dict:
    root = Path(args.root).resolve() if args.root else ROOT
    return {
        "root": root,
        "images_dir": Path(args.images_dir).resolve() if args.images_dir else root,
        "gt_dir": Path(args.ground_truth_dir).resolve()
        if args.ground_truth_dir
        else root / "ground_truth",
        "ocr_dir": Path(args.ocr_results_dir).resolve()
        if args.ocr_results_dir
        else root / "ocr_results",
        "report_dir": Path(args.report_dir).resolve()
        if args.report_dir
        else root / "reports",
        "manifest": Path(args.manifest).resolve()
        if args.manifest
        else root / "manifest.csv",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="실제 문제집 사진 OCR 평가 (CER/WER/Exact Match, API 호출 없음)"
    )
    parser.add_argument("--root", default=None, help="기본 경로 (기본: 이 스크립트 폴더)")
    parser.add_argument("--images-dir", default=None, help="이미지 폴더 (기본: root)")
    parser.add_argument("--ground-truth-dir", default=None, help="정답 폴더")
    parser.add_argument("--ocr-results-dir", default=None, help="OCR 결과 폴더")
    parser.add_argument("--manifest", default=None, help="manifest.csv 경로")
    parser.add_argument("--report-dir", default=None, help="리포트 출력 폴더")
    parser.add_argument("--normalization", choices=metrics.VALID_NORMALIZATIONS, default="nfkc")
    parser.add_argument("--sort-lines", action="store_true", help="줄 순서를 무시하고 내용만 비교")
    parser.add_argument(
        "--no-mask-markers",
        dest="mask_markers",
        action="store_false",
        help="정답의 [판독불가]/[잘림]/[덧씀: ...] 표시를 제거하지 않는다",
    )
    parser.set_defaults(mask_markers=True)
    parser.add_argument("--init", action="store_true", help="폴더·manifest·GT 템플릿 생성")
    parser.add_argument("--force", action="store_true", help="--init 시 manifest 덮어쓰기")
    parser.add_argument(
        "--no-create-gt-templates",
        action="store_true",
        help="--init 시 빈 GT 파일을 만들지 않는다",
    )
    parser.add_argument("--demo", action="store_true", help="합성 데이터로 지표 점검")
    parser.add_argument("--no-write", action="store_true", help="리포트 파일을 쓰지 않는다")
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="모든 이미지가 평가되지 않으면 종료 코드 2",
    )
    args = parser.parse_args(argv)

    if args.demo:
        return demo()

    paths = _paths_from_args(args)
    args.root = paths["root"]

    if args.init:
        init_workspace(
            paths["root"],
            paths["images_dir"],
            paths["gt_dir"],
            paths["ocr_dir"],
            paths["report_dir"],
            paths["manifest"],
            force=args.force,
            create_gt_templates=not args.no_create_gt_templates,
        )
        return 0

    images = image_files(paths["images_dir"])
    if not images:
        print(f"[error] 이미지가 없습니다: {paths['images_dir']}", file=sys.stderr)
        return 1

    rows = load_rows(
        root=paths["root"],
        images_dir=paths["images_dir"],
        gt_dir=paths["gt_dir"],
        ocr_dir=paths["ocr_dir"],
        manifest_path=paths["manifest"],
    )
    rows = evaluate_rows(
        rows,
        root=paths["root"],
        images_dir=paths["images_dir"],
        gt_dir=paths["gt_dir"],
        ocr_dir=paths["ocr_dir"],
        normalization=args.normalization,
        sort_lines=args.sort_lines,
        mask_markers=args.mask_markers,
    )
    report = build_report(rows, args=args, images_total=len(images))
    report_paths = None if args.no_write else write_reports(report, paths["report_dir"])
    print_summary(report, report_paths)

    if args.require_complete:
        counts = Counter(row["status"] for row in rows)
        if counts.get("evaluated", 0) != len(images):
            print(
                "[error] 모든 이미지가 평가되지 않았습니다: {}".format(dict(counts)),
                file=sys.stderr,
            )
            return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
