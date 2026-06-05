"""Cloudflare/download-link delivery helpers for Image2 print finals.

Formal print finals must not be uploaded back into chat/Feishu Cloud Space as the
primary asset.  This module publishes a sealed ZIP to a Cloudflare-exposed
HTTP root, then verifies external HTTP 200 and SHA-256 freshness before the
worker posts only a notification/link in chat.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

PRINT_ZIP_KINDS: tuple[str, ...] = ("preview", "pdf", "psd")


class CloudDeliveryError(RuntimeError):
    """Raised when a print final cannot be safely exposed via download URL."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _safe_name(value: Any, fallback: str = "image2-print") -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("._-")
    return (text or fallback)[:120]


def _env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    merged = dict(os.environ)
    if environ:
        merged.update({str(k): str(v) for k, v in environ.items()})
    return merged


def _base_url(env: Mapping[str, str]) -> str:
    return str(
        env.get("IMAGE2_CLOUDFLARE_DOWNLOAD_BASE_URL")
        or env.get("IMAGE2_DOWNLOAD_BASE_URL")
        or env.get("DELIVERY_BASE_URL")
        or "https://downloads.bjhz.org/"
    ).strip().rstrip("/") + "/"


def _export_root(env: Mapping[str, str]) -> Path:
    return Path(
        str(
            env.get("IMAGE2_CLOUDFLARE_EXPORT_ROOT")
            or env.get("IMAGE2_DELIVERY_EXPORT_ROOT")
            or env.get("DELIVERY_EXPORT_ROOT")
            or "/Users/market/delivery-exports"
        )
    ).expanduser()


def _print_package_entries(package_result: Mapping[str, Any]) -> list[tuple[str, Path]]:
    mapping = {
        "preview": Path(str(package_result.get("preview_path") or "")).expanduser(),
        "pdf": Path(str(package_result.get("pdf_path") or "")).expanduser(),
        "psd": Path(str(package_result.get("psd_path") or "")).expanduser(),
    }
    entries: list[tuple[str, Path]] = []
    for kind in PRINT_ZIP_KINDS:
        path = mapping[kind]
        if not path.is_file():
            raise CloudDeliveryError(f"print package missing {kind}: {path}")
        entries.append((kind, path))
    return entries


def _zip_name(package_result: Mapping[str, Any], *, job_dir: Path) -> str:
    prefix = _safe_name(package_result.get("filename_prefix") or job_dir.name)
    width = package_result.get("width_mm") or ""
    height = package_result.get("height_mm") or ""
    dpi = package_result.get("dpi") or ""
    spec = f"_{width}x{height}mm_{dpi}dpi" if width and height and dpi else ""
    return f"{prefix}{spec}_formal-print.zip"


def build_print_zip_for_download(
    *,
    package_result: Mapping[str, Any],
    job_dir: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Build the formal print ZIP with exactly preview/PDF/PSD.

    High-res PNG and intermediary working files can remain in the local job
    folder, but the formal ZIP contract is intentionally narrow.
    """
    root = Path(output_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    entries = _print_package_entries(package_result)
    zip_path = root / _zip_name(package_result, job_dir=Path(job_dir))
    if zip_path.exists():
        zip_path.unlink()
    manifest: list[dict[str, Any]] = []
    used_names: set[str] = set()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for kind, source in entries:
            suffix = source.suffix.lower()
            if kind == "preview":
                arcname = f"01_preview{suffix or '.png'}"
            elif kind == "pdf":
                arcname = f"02_pdf_proof{suffix or '.pdf'}"
            else:
                arcname = f"03_flat_single_layer_psd{suffix or '.psd'}"
            # Keep the contract deterministic and exactly three entries.
            if arcname in used_names:
                raise CloudDeliveryError(f"duplicate ZIP entry name: {arcname}")
            used_names.add(arcname)
            zf.write(source, arcname=arcname)
            manifest.append({
                "kind": kind,
                "arcname": arcname,
                "source_path": str(source),
                "source_sha256": sha256_file(source),
                "source_size": source.stat().st_size,
            })
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
    if names != [item["arcname"] for item in manifest] or len(names) != 3:
        raise CloudDeliveryError("formal ZIP contract violated: expected exactly preview/PDF/PSD")
    return {
        "status": "pass",
        "zip_path": str(zip_path),
        "zip_name": zip_path.name,
        "zip_sha256": sha256_file(zip_path),
        "zip_size": zip_path.stat().st_size,
        "entries": manifest,
        "entry_count": len(manifest),
        "allowed_kinds": list(PRINT_ZIP_KINDS),
    }


def _copy_to_export_root(zip_path: Path, *, export_root: Path, job_dir: Path) -> Path:
    task_dir = export_root / _safe_name(job_dir.name, "image2-print")
    task_dir.mkdir(parents=True, exist_ok=True)
    target = task_dir / zip_path.name
    if zip_path.resolve() != target.resolve():
        shutil.copy2(zip_path, target)
    return target


def _http_download_sha(url: str, *, timeout: int = 60, opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    open_func = opener or urllib.request.urlopen
    req = urllib.request.Request(url, headers={"User-Agent": "Hermes-Image2-Delivery/1.0"})
    with open_func(req, timeout=timeout) as response:
        status = int(getattr(response, "status", 200) or 200)
        data = response.read()
        headers = dict(getattr(response, "headers", {}) or {})
    return {
        "http_status": status,
        "downloaded_sha256": hashlib.sha256(data).hexdigest(),
        "downloaded_size": len(data),
        "headers": {str(k): str(v) for k, v in headers.items() if str(k).lower() in {"content-length", "content-type", "etag", "last-modified"}},
    }


def publish_print_package_to_cloudflare(
    *,
    package_result: Mapping[str, Any],
    job_dir: Path,
    environ: Mapping[str, str] | None = None,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Publish a formal print ZIP and verify Cloudflare-facing download bytes."""
    env = _env(environ)
    root = Path(job_dir).expanduser()
    local_zip_dir = root / "print" / "delivery"
    build = build_print_zip_for_download(package_result=package_result, job_dir=root, output_dir=local_zip_dir)
    export_root = _export_root(env)
    public_zip = _copy_to_export_root(Path(build["zip_path"]), export_root=export_root, job_dir=root)
    base = _base_url(env)
    url = f"{base}{_safe_name(root.name)}/{public_zip.name}"
    timeout = int(str(env.get("IMAGE2_CLOUDFLARE_VERIFY_TIMEOUT") or env.get("IMAGE2_DELIVERY_VERIFY_TIMEOUT") or 60))
    verified = _http_download_sha(url, timeout=timeout, opener=opener)
    ok = verified.get("http_status") == 200 and verified.get("downloaded_sha256") == build.get("zip_sha256") and verified.get("downloaded_size") == build.get("zip_size")
    result = {
        "status": "verified" if ok else "failed",
        "verified": bool(ok),
        "delivery_mode": "cloudflare_download_url",
        "base_url": base.rstrip("/"),
        "export_root": str(export_root),
        "public_path": str(public_zip),
        "url": url,
        "sha256": build.get("zip_sha256"),
        "size": build.get("zip_size"),
        "zip_manifest": build,
        "http_verification": verified,
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }
    reports_dir = root / "print" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "cloudflare_delivery.json").write_text(_safe_json(result), encoding="utf-8")
    if not ok:
        raise CloudDeliveryError(
            "Cloudflare download verification failed: "
            f"http={verified.get('http_status')} sha_match={verified.get('downloaded_sha256') == build.get('zip_sha256')}"
        )
    return result
