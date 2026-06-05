"""Hermes-owned Image2 print-final lane utilities.

This module intentionally does not live under ``marketing-hub/scripts``. It is
used by the Feishu Image2 worker after a preview has been approved and a user
asks for a printable PSD/PDF final.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from PIL import Image

_PRINT_ACTION_RE = re.compile(r"(定稿|印刷版|印刷稿|正式稿|正式印刷|打样|出\s*(?:PSD|PDF)|生成\s*(?:PSD|PDF)|proof\s*PDF)", re.I)
_NEGATE_PRINT_RE = re.compile(r"(不要|别|不|不是|不需要|不用|禁止|无需|勿)\s*(生成|做|出|印|打|发)", re.I)
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[x×＊*]\s*(\d+(?:\.\d+)?)\s*(mm|毫米|cm|厘米|m|米)?", re.I)
_DPI_RE = re.compile(r"(\d{2,3})\s*dpi", re.I)
_BLEED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(mm|毫米|cm|厘米)?\s*出血", re.I)
_PAGE_SIZES = {
    "A4": (210, 297),
    "Ａ４": (210, 297),
    "a4": (210, 297),
    "A3": (297, 420),
    "Ａ３": (297, 420),
    "a3": (297, 420),
}
PRINT_DPI = 150
PRINT_BLEED_MM = 3


def should_handle_print_request(text: str) -> bool:
    raw = str(text or "")
    if not _PRINT_ACTION_RE.search(raw):
        return False
    # If the text is explicitly negating the print action (e.g. "不要生成印刷稿"),
    # treat it as NOT a print request.
    if _NEGATE_PRINT_RE.search(raw):
        return False
    return True


def _unit_to_mm(value: float, unit: str | None) -> int:
    unit = (unit or "").lower()
    if unit in {"m", "米"}:
        return int(round(value * 1000))
    if unit in {"mm", "毫米"}:
        return int(round(value))
    return int(round(value * 10))


def default_dpi_for_size(width_mm: int, height_mm: int, *, quality_hint: str = "") -> int:
    del width_mm, height_mm, quality_hint
    return PRINT_DPI


def pixels_for_mm(mm: int, dpi: int) -> int:
    return int(round(float(mm) / 25.4 * int(dpi)))


def _explicit_orientation(text: str) -> str:
    raw = str(text or "")
    if any(word in raw for word in ("横版", "横向", "横幅", "横屏")):
        return "landscape"
    if any(word in raw for word in ("竖版", "竖向", "竖屏")):
        return "portrait"
    return ""


def _spec_with_recomputed_pixels(spec: Mapping[str, Any], *, width_mm: int, height_mm: int) -> dict[str, Any]:
    updated = dict(spec)
    dpi = int(updated.get("dpi") or default_dpi_for_size(width_mm, height_mm))
    updated["width_mm"] = int(width_mm)
    updated["height_mm"] = int(height_mm)
    updated["dpi"] = dpi
    updated["target_width_px"] = pixels_for_mm(width_mm, dpi)
    updated["target_height_px"] = pixels_for_mm(height_mm, dpi)
    updated["safe_margin_mm"] = 30 if max(width_mm, height_mm) >= 800 else int(updated.get("safe_margin_mm") or 10)
    return updated


def reconcile_print_spec_to_approved_orientation(
    spec: Mapping[str, Any],
    *,
    approved_image_path: Path,
    request_text: str = "",
    tolerance: float = 0.03,
) -> dict[str, Any]:
    """Orient print dimensions to the approved preview when the size is reversible.

    Users often say "40*60cm" to mean the physical short/long sides, while the
    approved design already fixes portrait vs landscape.  If the requested
    ratio is the inverse of the approved preview and no explicit orientation was
    stated, preserve the confirmed artwork by swapping width/height.
    """
    updated = dict(spec)
    try:
        width_mm = int(updated["width_mm"])
        height_mm = int(updated["height_mm"])
    except Exception:
        return updated
    if width_mm <= 0 or height_mm <= 0 or width_mm == height_mm:
        return updated
    if _explicit_orientation(request_text):
        updated["orientation_locked_by_text"] = True
        return updated
    approved = Path(approved_image_path).expanduser()
    try:
        source_w, source_h = _image_size(approved)
    except Exception:
        return updated
    if source_w <= 0 or source_h <= 0:
        return updated
    source_ratio = _aspect_ratio(source_w, source_h)
    requested_ratio = float(width_mm) / float(height_mm)
    swapped_ratio = float(height_mm) / float(width_mm)
    if abs(source_ratio - requested_ratio) <= tolerance:
        updated["orientation_adjustment"] = "kept_requested_orientation_matching_approved_preview"
        return updated
    if abs(source_ratio - swapped_ratio) <= tolerance:
        updated = _spec_with_recomputed_pixels(updated, width_mm=height_mm, height_mm=width_mm)
        updated["orientation_adjustment"] = "swapped_width_height_to_match_approved_preview_orientation"
        updated["original_width_mm"] = width_mm
        updated["original_height_mm"] = height_mm
        updated["approved_source_width_px"] = source_w
        updated["approved_source_height_px"] = source_h
        updated["approved_source_aspect_ratio"] = source_ratio
    return updated


def parse_print_spec(text: str, *, image_size_px: tuple[int, int] | None = None, allow_size_only: bool = False) -> dict[str, Any]:
    raw = str(text or "")
    has_print_action = should_handle_print_request(raw)
    if not has_print_action and not allow_size_only:
        return {"status": "not_print_request"}

    width_mm: int | None = None
    height_mm: int | None = None
    page_name = ""
    for key, size in _PAGE_SIZES.items():
        if key in raw:
            width_mm, height_mm = size
            page_name = key.upper().replace("Ａ", "A")
            break

    if width_mm is None or height_mm is None:
        match = _SIZE_RE.search(raw)
        if match:
            unit = match.group(3) or "cm"
            width_mm = _unit_to_mm(float(match.group(1)), unit)
            height_mm = _unit_to_mm(float(match.group(2)), unit)

    if width_mm is None or height_mm is None:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(m|米|cm|厘米|mm|毫米)\s*宽", raw, re.I)
        if m and image_size_px and image_size_px[0] > 0 and image_size_px[1] > 0:
            width_mm = _unit_to_mm(float(m.group(1)), m.group(2))
            height_mm = int(round(width_mm * image_size_px[1] / image_size_px[0]))

    if width_mm is None or height_mm is None:
        return {
            "status": "need_clarification",
            "need_clarification": "size_required",
            "message": "要出最终印刷稿，需要尺寸。比如：60×90cm、80×120cm、100×150cm，或 A3。",
        }

    dpi_match = _DPI_RE.search(raw)
    dpi = int(dpi_match.group(1)) if dpi_match else default_dpi_for_size(width_mm, height_mm, quality_hint=raw)
    bleed_match = _BLEED_RE.search(raw)
    bleed_mm = _unit_to_mm(float(bleed_match.group(1)), bleed_match.group(2) or "mm") if bleed_match else PRINT_BLEED_MM
    target_width_px = pixels_for_mm(width_mm, dpi)
    target_height_px = pixels_for_mm(height_mm, dpi)
    return {
        "status": "ok",
        "width_mm": int(width_mm),
        "height_mm": int(height_mm),
        "dpi": int(dpi),
        "target_width_px": int(target_width_px),
        "target_height_px": int(target_height_px),
        "bleed_mm": int(bleed_mm),
        "safe_margin_mm": 30 if max(width_mm, height_mm) >= 800 else 10,
        "output_psd_type": "flat_single_layer",
        "page_name": page_name,
        "upscale_mode": "fast_upscale",
        "terminology": "AI 超分 / 高分辨率重建",
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_safe_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(value), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _run(cmd: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=True)


def _float_env(environ: Mapping[str, str], key: str, default: float) -> float:
    try:
        return float(str(environ.get(key, default)).strip())
    except Exception:
        return float(default)


def _image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        width, height = image.size
    return int(width), int(height)


def _aspect_ratio(width: int, height: int) -> float:
    if int(height) <= 0:
        return 0.0
    return float(width) / float(height)


def package_flat_print_outputs(
    *,
    job_dir: Path,
    approved_image_path: Path,
    spec: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Create V1 print files: highres PNG, flat PSD, proof PDF, small preview."""
    env = dict(environ or {})
    approved = Path(approved_image_path).expanduser()
    if not approved.is_file():
        raise FileNotFoundError(str(approved))
    if str(spec.get("output_psd_type") or "") != "flat_single_layer":
        raise ValueError("only flat_single_layer PSD is supported in V1")
    width_mm = int(spec["width_mm"])
    height_mm = int(spec["height_mm"])
    dpi = int(spec["dpi"])
    bleed_mm = max(0, int(round(float(spec.get("bleed_mm") or 0))))
    target_w = int(spec.get("target_width_px") or pixels_for_mm(width_mm, dpi))
    target_h = int(spec.get("target_height_px") or pixels_for_mm(height_mm, dpi))
    canvas_w = pixels_for_mm(width_mm + bleed_mm * 2, dpi) if bleed_mm else target_w
    canvas_h = pixels_for_mm(height_mm + bleed_mm * 2, dpi) if bleed_mm else target_h
    bleed_x = max(0, (canvas_w - target_w) // 2)
    bleed_y = max(0, (canvas_h - target_h) // 2)
    task_id = Path(job_dir).name

    root = Path(job_dir) / "print"
    highres_dir = root / "highres"
    proof_dir = root / "proof"
    psd_dir = root / "psd"
    reports_dir = root / "reports"
    for d in (highres_dir, proof_dir, psd_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)
    highres = highres_dir / "highres.png"
    preview = proof_dir / "preview_1200.png"
    proof_pdf = proof_dir / "proof.pdf"
    psd = psd_dir / f"{task_id}_print_{width_mm}x{height_mm}mm_{dpi}dpi_flat.psd"

    approved_sha = sha256_file(approved)
    source_w, source_h = _image_size(approved)
    source_ratio = _aspect_ratio(source_w, source_h)
    target_ratio = _aspect_ratio(target_w, target_h)
    aspect_tolerance = _float_env(env, "IMAGE2_PRINT_ASPECT_RATIO_TOLERANCE", 0.03)
    aspect_delta = abs(source_ratio - target_ratio)
    aspect_mismatch = source_h > 0 and aspect_delta > aspect_tolerance
    if source_h <= 0 or aspect_mismatch:
        result = {
            "status": "fail",
            "reason": "source_aspect_ratio_mismatch",
            "approved_image_path": str(approved),
            "approved_sha256": approved_sha,
            "source_width_px": source_w,
            "source_height_px": source_h,
            "source_aspect_ratio": source_ratio,
            "target_width_px": target_w,
            "target_height_px": target_h,
            "bleed_mm": bleed_mm,
            "bleed_canvas_width_px": canvas_w,
            "bleed_canvas_height_px": canvas_h,
            "target_aspect_ratio": target_ratio,
            "aspect_ratio_tolerance": aspect_tolerance,
            "aspect_ratio_delta": aspect_delta,
            "aspect_mismatch": aspect_mismatch,
            "content_preserved": False,
            "scaling_policy": "reject_mismatched_confirmed_preview_before_print_packaging",
            "width_mm": width_mm,
            "height_mm": height_mm,
            "dpi": dpi,
            "output_psd_type": "flat_single_layer",
        }
        _write_safe_json(root / "spec.json", dict(spec))
        _write_safe_json(reports_dir / "package_report.json", result)
        return result

    py = str(env.get("IMAGE2_PRINT_SYSTEM_PYTHON") or "/usr/bin/python3")
    script = """
import sys
from PIL import Image
src, highres, preview, proof, w, h, canvas_w, canvas_h, bleed_x, bleed_y, dpi = sys.argv[1:]
w=int(w); h=int(h); canvas_w=int(canvas_w); canvas_h=int(canvas_h); bleed_x=int(bleed_x); bleed_y=int(bleed_y); dpi=int(dpi)
im = Image.open(src).convert('RGB')
trim = im.resize((w, h), Image.Resampling.LANCZOS)
canvas = Image.new('RGB', (canvas_w, canvas_h))
canvas.paste(trim, (bleed_x, bleed_y))
if bleed_y > 0:
    top = trim.crop((0, 0, w, 1)).resize((w, bleed_y), Image.Resampling.NEAREST)
    bottom = trim.crop((0, h - 1, w, h)).resize((w, canvas_h - bleed_y - h), Image.Resampling.NEAREST)
    canvas.paste(top, (bleed_x, 0))
    canvas.paste(bottom, (bleed_x, bleed_y + h))
if bleed_x > 0:
    left = canvas.crop((bleed_x, 0, bleed_x + 1, canvas_h)).resize((bleed_x, canvas_h), Image.Resampling.NEAREST)
    right = canvas.crop((bleed_x + w - 1, 0, bleed_x + w, canvas_h)).resize((canvas_w - bleed_x - w, canvas_h), Image.Resampling.NEAREST)
    canvas.paste(left, (0, 0))
    canvas.paste(right, (bleed_x + w, 0))
canvas.save(highres, 'PNG', dpi=(dpi, dpi))
scale2 = min(1200 / canvas_w, 1200 / canvas_h, 1.0)
pv = canvas.resize((max(1,int(round(canvas_w*scale2))), max(1,int(round(canvas_h*scale2)))), Image.Resampling.LANCZOS)
pv.save(preview, 'PNG')
canvas.save(proof, 'PDF', resolution=float(dpi))
"""
    run = runner or _run
    run([
        py, "-c", script,
        str(approved), str(highres), str(preview), str(proof_pdf),
        str(target_w), str(target_h), str(canvas_w), str(canvas_h), str(bleed_x), str(bleed_y), str(dpi),
    ], timeout=int(env.get("IMAGE2_PRINT_PACKAGE_TIMEOUT") or 600))
    run(["/usr/bin/sips", "-s", "format", "psd", str(highres), "--out", str(psd)], timeout=300)
    run(["/usr/bin/sips", "-s", "dpiWidth", str(dpi), "-s", "dpiHeight", str(dpi), str(psd), "--out", str(psd)], timeout=120)

    highres_sha = sha256_file(highres)
    result = {
        "status": "pass",
        "approved_image_path": str(approved),
        "approved_sha256": approved_sha,
        "highres_path": str(highres),
        "highres_sha256": highres_sha,
        "psd_path": str(psd),
        "pdf_path": str(proof_pdf),
        "preview_path": str(preview),
        "target_width_px": target_w,
        "target_height_px": target_h,
        "bleed_mm": bleed_mm,
        "bleed_canvas_width_px": canvas_w,
        "bleed_canvas_height_px": canvas_h,
        "bleed_left_px": bleed_x,
        "bleed_top_px": bleed_y,
        "source_width_px": source_w,
        "source_height_px": source_h,
        "source_aspect_ratio": source_ratio,
        "target_aspect_ratio": target_ratio,
        "aspect_ratio_tolerance": aspect_tolerance,
        "aspect_ratio_delta": aspect_delta,
        "aspect_mismatch": False,
        "content_preserved": True,
        "scaling_policy": "resize_confirmed_preview_to_trim_and_extend_edge_pixels_for_bleed",
        "width_mm": width_mm,
        "height_mm": height_mm,
        "dpi": dpi,
        "output_psd_type": "flat_single_layer",
        "sha_differs_from_approved": highres_sha != approved_sha,
    }
    _write_safe_json(root / "spec.json", dict(spec))
    if highres_sha == approved_sha:
        result["status"] = "fail"
        result["reason"] = "highres_sha_matches_approved_preview"
    _write_safe_json(reports_dir / "package_report.json", result)
    return result
