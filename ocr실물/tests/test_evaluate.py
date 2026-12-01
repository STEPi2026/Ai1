"""평가 하네스 로더·manifest·리포트 계약 테스트 (API 호출 없음)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import evaluate_ocr  # noqa: E402


def _make_images(directory: Path, count: int = 10) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    images = []
    for index in range(count):
        path = directory / f"KakaoTalk_{index:03d}.jpg"
        path.write_bytes(b"\xff\xd8\xff\xd9")
        images.append(path)
    return images


def test_extract_text_raw_text():
    assert evaluate_ocr._extract_text({"raw_text": "2x+3=7"}) == "2x+3=7"


def test_extract_text_full_text():
    assert evaluate_ocr._extract_text({"full_text": "2x+3=7"}) == "2x+3=7"


def test_extract_text_raw_lines():
    data = {"raw_text": None, "raw_lines": [{"text": "2x+3=7"}, {"text": "x=2"}]}
    assert evaluate_ocr._extract_text(data) == "2x+3=7\nx=2"


def test_extract_text_structured():
    data = {
        "problem": {"text": "2x+3=7"},
        "solution_steps": [{"text": "2x=4"}, {"text": "x=2"}],
    }
    assert evaluate_ocr._extract_text(data) == "2x+3=7\n2x=4\nx=2"


def test_extract_text_nested():
    assert evaluate_ocr._extract_text({"result": {"ocr_text": "abc"}}) == "abc"


def test_load_ocr_text_json_and_txt(tmp_path):
    json_path = tmp_path / "a.json"
    json_path.write_text(json.dumps({"raw_text": "2x+3=7"}), encoding="utf-8")
    assert evaluate_ocr.load_ocr_text(json_path) == "2x+3=7"

    txt_path = tmp_path / "a.txt"
    txt_path.write_text("2x+3=7", encoding="utf-8")
    assert evaluate_ocr.load_ocr_text(txt_path) == "2x+3=7"


def test_load_ocr_text_jsonl(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"text": "line1"}),
                json.dumps({"text": "line2"}),
            ]
        ),
        encoding="utf-8",
    )
    assert evaluate_ocr.load_ocr_text(path) == "line1\nline2"


def test_init_workspace_groups_and_templates(tmp_path):
    images_dir = tmp_path / "images"
    images = _make_images(images_dir, 10)
    manifest = tmp_path / "manifest.csv"
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"

    rows = evaluate_ocr.init_workspace(
        tmp_path,
        images_dir,
        gt_dir,
        ocr_dir,
        tmp_path / "reports",
        manifest,
        create_gt_templates=True,
    )

    assert manifest.exists()
    assert len(rows) == 10
    assert [row["group"] for row in rows[:5]] == ["scattered"] * 5
    assert [row["group"] for row in rows[5:]] == ["overlap"] * 5
    assert len(list(gt_dir.glob("*.txt"))) == 10
    assert (gt_dir / "README.md").exists()
    assert (ocr_dir / "README.md").exists()
    assert all(path.name.endswith(".jpg") for path in images)


def test_init_workspace_keeps_existing_gt(tmp_path):
    images_dir = tmp_path / "images"
    _make_images(images_dir, 1)
    gt_dir = tmp_path / "ground_truth"
    gt_dir.mkdir()
    existing = gt_dir / "KakaoTalk_000.txt"
    existing.write_text("기존 정답", encoding="utf-8")

    evaluate_ocr.init_workspace(
        tmp_path,
        images_dir,
        gt_dir,
        tmp_path / "ocr_results",
        tmp_path / "reports",
        tmp_path / "manifest.csv",
        create_gt_templates=True,
    )
    assert existing.read_text(encoding="utf-8") == "기존 정답"


def test_load_rows_adds_images_missing_from_manifest(tmp_path):
    images_dir = tmp_path / "images"
    _make_images(images_dir, 2)
    manifest = tmp_path / "manifest.csv"
    manifest.write_text(
        "image,group,ground_truth,ocr_result,note\n"
        "KakaoTalk_000.jpg,scattered,ground_truth/KakaoTalk_000.txt,ocr_results/KakaoTalk_000.json,\n",
        encoding="utf-8-sig",
    )
    rows = evaluate_ocr.load_rows(
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=tmp_path / "ground_truth",
        ocr_dir=tmp_path / "ocr_results",
        manifest_path=manifest,
    )
    assert len(rows) == 2
    assert rows[1]["image"] == "KakaoTalk_001.jpg"
    assert rows[1]["group"] == "unassigned"


def test_evaluate_rows_ok(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"
    gt_dir.mkdir()
    ocr_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("2x+3=7\nx=2", encoding="utf-8")
    (ocr_dir / (image.stem + ".json")).write_text(
        json.dumps({"raw_text": "2x+3=7\nx=2"}), encoding="utf-8"
    )
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": f"ocr_results/{image.stem}.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=ocr_dir,
        normalization="nfkc",
        sort_lines=False,
    )
    assert evaluated[0]["status"] == "evaluated"
    assert evaluated[0]["cer"] == 0.0
    assert evaluated[0]["ocr_text"] == "2x+3=7\nx=2"


def test_evaluate_rows_missing_inputs(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": "ground_truth/missing.txt",
            "ocr_result": "ocr_results/missing.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=tmp_path / "ground_truth",
        ocr_dir=tmp_path / "ocr_results",
        normalization="nfkc",
        sort_lines=False,
    )
    assert evaluated[0]["status"] == "missing_inputs"
    assert evaluated[0]["issues"] == ["missing_ground_truth", "missing_ocr_result"]


def test_evaluate_rows_missing_ocr_only(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    gt_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("2x+3=7", encoding="utf-8")
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": "ocr_results/missing.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=tmp_path / "ocr_results",
        normalization="nfkc",
        sort_lines=False,
    )
    assert evaluated[0]["status"] == "missing_ocr_result"


def test_evaluate_rows_empty_ocr_text(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"
    gt_dir.mkdir()
    ocr_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("2x+3=7", encoding="utf-8")
    (ocr_dir / (image.stem + ".json")).write_text(
        json.dumps({"raw_text": ""}), encoding="utf-8"
    )
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": f"ocr_results/{image.stem}.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=ocr_dir,
        normalization="nfkc",
        sort_lines=False,
    )
    assert evaluated[0]["status"] == "empty_ocr_text"


def test_evaluate_rows_empty_ground_truth(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"
    gt_dir.mkdir()
    ocr_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("", encoding="utf-8")
    (ocr_dir / (image.stem + ".json")).write_text(
        json.dumps({"raw_text": "2x+3=7"}), encoding="utf-8"
    )
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": f"ocr_results/{image.stem}.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=ocr_dir,
        normalization="nfkc",
        sort_lines=False,
    )
    assert evaluated[0]["status"] == "empty_ground_truth"


def test_mask_markers():
    masked = evaluate_ocr.mask_unreadable_markers("x [판독불가] + [잘림] [덧씀: 1/2]")
    assert "[판독불가]" not in masked
    assert "[잘림]" not in masked
    assert "[덧씀:" not in masked
    assert masked.replace(" ", "") == "x+"
    assert evaluate_ocr.mask_unreadable_markers("판독불가 아님") == "판독불가 아님"


def test_evaluate_rows_masks_markers_by_default(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"
    gt_dir.mkdir()
    ocr_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("2x+3=7 [판독불가]", encoding="utf-8")
    (ocr_dir / (image.stem + ".json")).write_text(
        json.dumps({"raw_text": "2x+3=7"}), encoding="utf-8"
    )
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": f"ocr_results/{image.stem}.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=ocr_dir,
        normalization="nfkc",
        sort_lines=False,
        mask_markers=True,
    )
    assert evaluated[0]["status"] == "evaluated"
    assert evaluated[0]["cer_no_space"] == 0.0


def test_evaluate_rows_can_keep_markers(tmp_path):
    images_dir = tmp_path / "images"
    image = _make_images(images_dir, 1)[0]
    gt_dir = tmp_path / "ground_truth"
    ocr_dir = tmp_path / "ocr_results"
    gt_dir.mkdir()
    ocr_dir.mkdir()
    (gt_dir / (image.stem + ".txt")).write_text("2x+3=7 [판독불가]", encoding="utf-8")
    (ocr_dir / (image.stem + ".json")).write_text(
        json.dumps({"raw_text": "2x+3=7"}), encoding="utf-8"
    )
    rows = [
        {
            "image": image.name,
            "group": "scattered",
            "ground_truth": f"ground_truth/{image.stem}.txt",
            "ocr_result": f"ocr_results/{image.stem}.json",
        }
    ]
    evaluated = evaluate_ocr.evaluate_rows(
        rows,
        root=tmp_path,
        images_dir=images_dir,
        gt_dir=gt_dir,
        ocr_dir=ocr_dir,
        normalization="nfkc",
        sort_lines=False,
        mask_markers=False,
    )
    assert evaluated[0]["status"] == "evaluated"
    assert evaluated[0]["cer_no_space"] > 0


def test_demo_runs(capsys):
    assert evaluate_ocr.demo() == 0
    out = capsys.readouterr().out
    assert "CER" in out
    assert "WER" in out


def test_report_files_and_rendering(tmp_path):
    from types import SimpleNamespace

    rows = [
        {
            "image": "a.jpg",
            "group": "scattered",
            "status": "evaluated",
            "ground_truth_path": "gt/a.txt",
            "ocr_result_path": "ocr/a.json",
            "ground_truth_text": "2x+3=7",
            "ocr_text": "2x+3=7",
            **evaluate_ocr.metrics.evaluate_pair("2x+3=7", "2x+3=7"),
        },
        {
            "image": "b.jpg",
            "group": "overlap",
            "status": "missing_inputs",
            "ground_truth_path": "gt/b.txt",
            "ocr_result_path": "ocr/b.json",
            "issues": ["empty_ground_truth", "missing_ocr_result"],
        },
    ]
    args = SimpleNamespace(
        root=tmp_path,
        normalization="nfkc",
        sort_lines=False,
        mask_markers=True,
    )
    report = evaluate_ocr.build_report(rows, args=args, images_total=2)
    paths = evaluate_ocr.write_reports(report, tmp_path / "reports")

    report_json = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert report_json["summary"]["overall"]["count"] == 1
    assert report_json["counts"]["missing_inputs"] == 1

    markdown = Path(paths["md"]).read_text(encoding="utf-8")
    assert "# OCR 텍스트 평가 리포트" in markdown
    assert "missing_inputs" in markdown
    assert "empty_ground_truth" in markdown

    csv_text = Path(paths["csv"]).read_text(encoding="utf-8-sig")
    assert "issues" in csv_text
    assert "a.jpg" in csv_text and "b.jpg" in csv_text


def test_no_network_imports_in_harness():
    forbidden = ("import httpx", "import requests", "from app", "import google")
    for name in ("metrics.py", "evaluate_ocr.py"):
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            assert not stripped.startswith(forbidden)
            assert "google.cloud" not in stripped
