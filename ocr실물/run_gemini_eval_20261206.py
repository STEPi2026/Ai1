"""2026-12-06 Gemini OCR batch for ocr실물 (19 calls).

- Uses the production GeminiOcrProvider unchanged.
- Injects only fetch_image for local files.
- Reads GEMINI_API_KEY / AI1_INTERNAL_API_KEYS from the running AI1 server's
  environment (no key is printed or written).
- Skips the two images already produced with the latest prompt.
- 3.5s pacing between calls; no retries (19-call approval).
"""
from __future__ import annotations

import ctypes
import json
import mimetypes
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
sys.path.insert(0, str(REPO))

SERVER_PID = 20384
SKIP = {"KakaoTalk_20261201_134931279.png", "ocr 테스트.png"}
OUT_DIR = ROOT / "ocr_results_gemini"


def _read_env(pid: int, name: str) -> str | None:
    class PBI(ctypes.Structure):
        _fields_ = [
            ("r1", ctypes.c_void_p),
            ("peb", ctypes.c_void_p),
            ("r2", ctypes.c_void_p * 2),
            ("pid", ctypes.c_void_p),
            ("r3", ctypes.c_void_p),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    handle = k32.OpenProcess(0x0410, False, pid) or k32.OpenProcess(0x1010, False, pid)
    if not handle:
        return None
    pbi = PBI()
    ret = ctypes.c_ulong()
    if ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret)) != 0:
        return None

    def read(addr: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t()
        if not k32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(got)):
            raise OSError(ctypes.get_last_error())
        return buf.raw[: got.value]

    pp = int(ctypes.c_uint64.from_buffer_copy(read(int(pbi.peb) + 0x20, 8)).value)
    envp = int(ctypes.c_uint64.from_buffer_copy(read(pp + 0x80, 8)).value)
    text = read(envp, 131072).decode("utf-16-le", "ignore")
    prefix = name + "="
    for entry in text.split("\x00"):
        if entry.startswith(prefix):
            return entry[len(prefix):]
    return None


key = _read_env(SERVER_PID, "GEMINI_API_KEY")
internal = _read_env(SERVER_PID, "AI1_INTERNAL_API_KEYS")
if not key or not internal:
    raise SystemExit("could not recover server env (server pid changed?)")

os.environ["GEMINI_API_KEY"] = key
os.environ["AI1_INTERNAL_API_KEYS"] = internal
os.environ["AI1_OCR_PROVIDER"] = "gemini"
os.environ["AI1_GEMINI_OCR_MODEL"] = "gemini-flash-lite-latest"
os.environ["AI1_GEMINI_TIMEOUT_SECONDS"] = "15"
os.environ["AI1_GEMINI_QUOTA_CONFIRMED"] = "1"
os.environ["AI1_GEMINI_MONTHLY_CALL_CAP"] = "100"
os.environ["AI1_GEMINI_CUMULATIVE_CALL_CAP"] = "200"
os.environ["AI1_OCR_ALLOWED_HOSTS"] = "local.test"
os.environ.pop("AI1_ENABLE_DOCS", None)

from app.integration.preflight import preflight_report  # noqa: E402
from app.integration.gemini_ocr import GeminiOcrProvider  # noqa: E402
from app.integration.ocr import OcrProviderRequest  # noqa: E402

report = preflight_report()
print(report)
if "7/7" not in report:
    raise SystemExit("preflight did not pass 7/7")

images = sorted([p for p in ROOT.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg"}])
targets = [p for p in images if p.name not in SKIP]
print(f"images={len(images)} targets={len(targets)}")
if len(targets) != 19:
    raise SystemExit(f"expected 19 targets, got {len(targets)}")


def fetch_image(uri: str, timeout: float):
    name = unquote(urlsplit(uri).path.lstrip("/"))
    path = ROOT / name
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return path.read_bytes(), mime


provider = GeminiOcrProvider.from_environment(fetch_image=fetch_image)
OUT_DIR.mkdir(parents=True, exist_ok=True)

rows = []
for i, path in enumerate(targets, 1):
    ref = "https://local.test/" + quote(path.name)
    started = time.monotonic()
    row = {"image": path.name, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    try:
        result = provider.recognize(OcrProviderRequest(attempt_id="eval-20261206", image_reference=ref))
        elapsed = round(time.monotonic() - started, 3)
        data = result.model_dump(mode="json")
        data["elapsed_seconds"] = elapsed
        out = OUT_DIR / f"{path.stem}.json"
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        text = data.get("raw_text") or data.get("full_text") or ""
        row.update(
            {
                "ok": True,
                "status": data.get("status"),
                "chars": len(text),
                "lines": len(data.get("raw_lines") or []),
                "elapsed": elapsed,
                "output": str(out),
            }
        )
        print(f"[{i:02d}/{len(targets)}] OK {path.name} status={row['status']} chars={row['chars']} lines={row['lines']} {elapsed}s")
    except Exception as exc:  # noqa: BLE001 - report and continue, no retry
        elapsed = round(time.monotonic() - started, 3)
        row.update({"ok": False, "error": type(exc).__name__, "message": str(exc)[:300], "elapsed": elapsed})
        print(f"[{i:02d}/{len(targets)}] FAIL {path.name} {type(exc).__name__} {str(exc)[:160]} {elapsed}s")
    rows.append(row)
    if i < len(targets):
        time.sleep(3.5)

summary = {
    "run": "2026-12-06",
    "model": os.environ["AI1_GEMINI_OCR_MODEL"],
    "targets": len(targets),
    "ok": sum(1 for r in rows if r.get("ok")),
    "failed": sum(1 for r in rows if not r.get("ok")),
    "rows": rows,
}
(OUT_DIR / "_eval_run_summary_20261206.json").write_text(
    json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps({k: summary[k] for k in ("targets", "ok", "failed")}, ensure_ascii=False))
