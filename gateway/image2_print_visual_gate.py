"""Print visual gate — verify print reconstruction matches approved preview."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from PIL import Image


def _safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _aspect_ratio(width: int, height: int) -> float:
    if height <= 0:
        return 0.0
    return float(width) / float(height)


def _safe_margin_px(package_result: Mapping[str, Any]) -> int:
    dpi = int(package_result.get("dpi") or 200)
    safe_mm = int(package_result.get("safe_margin_mm") or 10)
    return max(12, int(round(float(safe_mm) / 25.4 * dpi)))


def _trim_box(package_result: Mapping[str, Any], image_size: tuple[int, int]) -> tuple[int, int, int, int]:
    width, height = image_size
    left = int(package_result.get("bleed_left_px") or 0)
    top = int(package_result.get("bleed_top_px") or 0)
    target_w = int(package_result.get("target_width_px") or max(0, width - left * 2))
    target_h = int(package_result.get("target_height_px") or max(0, height - top * 2))
    right = min(width, left + target_w)
    bottom = min(height, top + target_h)
    if right <= left or bottom <= top:
        return 0, 0, width, height
    return left, top, right, bottom


def _edge_foreground_density(edge: Image.Image, reference: Image.Image) -> float:
    if edge.width <= 0 or edge.height <= 0 or reference.width <= 0 or reference.height <= 0:
        return 0.0
    edge_rgb = edge.convert("RGB")
    ref_rgb = reference.convert("RGB").resize(edge_rgb.size)
    foreground = 0
    total = edge_rgb.width * edge_rgb.height
    for edge_pixel, ref_pixel in zip(edge_rgb.getdata(), ref_rgb.getdata()):
        edge_luma = 0.299 * edge_pixel[0] + 0.587 * edge_pixel[1] + 0.114 * edge_pixel[2]
        ref_luma = 0.299 * ref_pixel[0] + 0.587 * ref_pixel[1] + 0.114 * ref_pixel[2]
        color_delta = sum(abs(int(a) - int(b)) for a, b in zip(edge_pixel, ref_pixel)) / 3.0
        if abs(edge_luma - ref_luma) > 36 or color_delta > 42:
            foreground += 1
    return foreground / float(total)


def _edge_text_safety_check(path: Path, package_result: Mapping[str, Any]) -> dict[str, Any]:
    with Image.open(path) as image:
        trim = image.convert("RGB").crop(_trim_box(package_result, image.size))
    width, height = trim.size
    safe = min(_safe_margin_px(package_result), max(12, width // 8), max(12, height // 8))
    # Title/subtitle bands: text crowding here is the common failure mode for
    # tall restaurant posters. Food may intentionally bleed, so do not treat
    # every lower-edge dark pixel as text.
    bands = {
        "headline_band": (int(height * 0.06), int(height * 0.45)),
    }
    checks: dict[str, float] = {}
    reasons: list[str] = []
    threshold = float(package_result.get("text_edge_density_threshold") or 0.45)
    for band_name, (y1, y2) in bands.items():
        y1 = max(0, min(height, y1))
        y2 = max(y1, min(height, y2))
        if y2 <= y1:
            continue
        left_density = _edge_foreground_density(
            trim.crop((0, y1, safe, y2)),
            trim.crop((safe, y1, min(width, safe * 2), y2)),
        )
        right_density = _edge_foreground_density(
            trim.crop((width - safe, y1, width, y2)),
            trim.crop((max(0, width - safe * 2), y1, width - safe, y2)),
        )
        checks[f"{band_name}_left_density"] = left_density
        checks[f"{band_name}_right_density"] = right_density
        if left_density > threshold:
            reasons.append(f"text_safe_margin_left_{band_name}")
        if right_density > threshold:
            reasons.append(f"text_safe_margin_right_{band_name}")

    top_density = _edge_foreground_density(
        trim.crop((0, 0, width, safe)),
        trim.crop((0, safe, width, min(height, safe * 2))),
    )
    bottom_density = _edge_foreground_density(
        trim.crop((0, height - safe, width, height)),
        trim.crop((0, max(0, height - safe * 2), width, height - safe)),
    )
    checks["top_edge_density"] = top_density
    checks["bottom_edge_density"] = bottom_density
    # Top/bottom thresholds are higher because full-canvas photography can have
    # legitimate edge detail; they still catch copy pressing into trim/bleed.
    cap_threshold = max(0.55, threshold)
    if top_density > cap_threshold:
        reasons.append("text_or_high_contrast_content_too_close_to_top_trim")
    if bottom_density > cap_threshold:
        reasons.append("text_or_high_contrast_content_too_close_to_bottom_trim")
    return {
        "status": "pass" if not reasons else "fail",
        "reasons": reasons,
        "safe_margin_px": safe,
        "checked_path": str(path),
        "densities": checks,
        "density_threshold": threshold,
    }


def evaluate_print_visual_gate(
    *,
    job_dir: Any,
    approved_image_path: Any,
    print_source_path: Any,
    package_result: Mapping[str, Any],
    reconstruction_result: Mapping[str, Any],
    tolerance: float = 0.03,
    **kwargs: Any,
) -> dict[str, Any]:
    del kwargs
    reasons: list[str] = []
    warnings: list[str] = []
    root = Path(job_dir)

    if package_result.get("status") != "pass":
        reasons.append("print_package_not_pass")
    policy = str(package_result.get("scaling_policy") or "")
    if any(token in policy for token in ("blur", "contain_design_inside", "background", "center_crop")):
        reasons.append("forbidden_print_scaling_policy")
    if package_result.get("aspect_mismatch") is True:
        reasons.append("source_aspect_ratio_mismatch")
    if package_result.get("content_preserved") is not True:
        reasons.append("content_not_marked_preserved")

    approved_path = Path(approved_image_path).expanduser()
    source_path = Path(print_source_path).expanduser()
    highres_path = Path(str(package_result.get("highres_path") or "")).expanduser()
    preview_path = Path(str(package_result.get("preview_path") or "")).expanduser()
    for label, path in (("approved", approved_path), ("print_source", source_path), ("highres", highres_path), ("preview", preview_path)):
        if not path.is_file():
            reasons.append(f"{label}_file_missing")

    source_ratio = float(package_result.get("source_aspect_ratio") or 0.0)
    target_ratio = float(package_result.get("target_aspect_ratio") or 0.0)
    if source_ratio and target_ratio and abs(source_ratio - target_ratio) > tolerance:
        reasons.append("print_source_target_aspect_ratio_drift")

    edge_check: dict[str, Any] = {"status": "skipped", "reason": "highres_missing"}
    if highres_path.is_file():
        try:
            edge_check = _edge_text_safety_check(highres_path, package_result)
            if edge_check.get("status") != "pass":
                reasons.extend(str(reason) for reason in edge_check.get("reasons", []))
        except Exception as exc:  # noqa: BLE001 - visual gate should report cleanly
            reasons.append("print_edge_text_safety_check_failed")
            edge_check = {"status": "error", "error": f"{exc.__class__.__name__}: {exc}"}

    if approved_path.is_file() and source_path.is_file():
        try:
            with Image.open(approved_path) as approved, Image.open(source_path) as source:
                approved_ratio = _aspect_ratio(*approved.size)
                rebuilt_ratio = _aspect_ratio(*source.size)
            if approved_ratio and rebuilt_ratio and abs(approved_ratio - rebuilt_ratio) > tolerance:
                reasons.append("approved_to_print_source_aspect_drift")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"approved_source_compare_unavailable:{exc.__class__.__name__}")

    result = {
        "status": "pass" if not reasons else "fail",
        "reasons": sorted(set(reasons)),
        "warnings": warnings,
        "edge_text_safety": edge_check,
        "checks": {
            "approved_image_path": str(approved_path),
            "print_source_path": str(source_path),
            "highres_path": str(highres_path),
            "preview_path": str(preview_path),
            "scaling_policy": policy,
            "source_aspect_ratio": source_ratio,
            "target_aspect_ratio": target_ratio,
            "tolerance": tolerance,
            "reconstruction_status": reconstruction_result.get("status"),
        },
    }
    try:
        reports_dir = root / "print" / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / "print_visual_gate.json").write_text(_safe_json(result), encoding="utf-8")
    except Exception:
        pass
    return result
