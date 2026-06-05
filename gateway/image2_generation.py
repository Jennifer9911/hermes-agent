"""Image generation runners for Hermes-owned Image2 jobs."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from PIL import Image

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def _safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _extract_json(text: str) -> Any:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = re.search(r"(\[[\s\S]*\]|\{[\s\S]*\})", raw)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def _normalise_opencli_file(value: Any) -> str:
    text = str(value or "").strip()
    # OpenCLI table/json rows may preserve the display emoji prefix.
    text = text.replace("📁", "").strip()
    if text in {"", "-"}:
        return ""
    return str(Path(text).expanduser())


def _saved_files_from_rows(rows: Any) -> list[str]:
    if isinstance(rows, Mapping):
        rows = [rows]
    if not isinstance(rows, list):
        return []
    files: list[str] = []
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status") or "").lower()
        path_text = _normalise_opencli_file(item.get("file"))
        if "saved" not in status and not path_text:
            continue
        if not path_text:
            continue
        path = Path(path_text).expanduser()
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            files.append(str(path))
    return list(dict.fromkeys(files))


def _first_link(rows: Any) -> str:
    if isinstance(rows, Mapping):
        rows = [rows]
    if isinstance(rows, list):
        for item in rows:
            if isinstance(item, Mapping):
                link = str(item.get("link") or item.get("page_url") or "").replace("🔗", "").strip()
                if link and link != "-":
                    return link
    return ""


def _source_image_path(source_files: Sequence[Any] | None) -> str:
    for item in source_files or []:
        if isinstance(item, (str, os.PathLike)):
            path = Path(str(item)).expanduser()
        elif isinstance(item, Mapping):
            path = Path(str(item.get("path") or item.get("local_path") or item.get("file_path") or "")).expanduser()
        else:
            continue
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            return str(path)
    return ""


def _image2_api_aspect(job_dir: Path) -> str:
    """Map Image2 poster ratios to the coarse aspect values used by image_gen."""
    compiled_path = Path(job_dir) / "compiled_prompt.json"
    try:
        compiled = json.loads(compiled_path.read_text(encoding="utf-8"))
    except Exception:
        compiled = {}
    values: list[str] = []
    if isinstance(compiled, Mapping):
        for container in (
            compiled.get("brief"),
            compiled.get("visual_brief_summary"),
            compiled,
        ):
            if not isinstance(container, Mapping):
                continue
            constraints = container.get("constraints")
            if isinstance(constraints, Mapping):
                values.append(str(constraints.get("aspect_ratio") or ""))
            values.append(str(container.get("aspect_ratio") or ""))
    text = " ".join(value.strip().lower() for value in values if value and value.strip())
    for match in re.finditer(r"(\d+(?:\.\d+)?)\s*[:x×*]\s*(\d+(?:\.\d+)?)", text):
        try:
            width = float(match.group(1))
            height = float(match.group(2))
        except ValueError:
            continue
        if height > width:
            return "portrait"
        if width > height:
            return "landscape"
        return "square"
    if any(token in text for token in ("portrait", "1:2", "2:3", "3:4", "4:5", "9:16", "竖")):
        return "portrait"
    if any(token in text for token in ("square", "1:1", "方")):
        return "square"
    return "landscape"


def _ratio_from_text(value: Any) -> tuple[str, float]:
    text = str(value or "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)\s*[:：xX×*]\s*(\d+(?:\.\d+)?)", text)
    if not match:
        return "", 0.0
    try:
        width = float(match.group(1))
        height = float(match.group(2))
    except ValueError:
        return "", 0.0
    if width <= 0 or height <= 0:
        return "", 0.0
    return f"{match.group(1)}:{match.group(2)}", width / height


def _image2_exact_aspect(job_dir: Path) -> tuple[str, float]:
    compiled_path = Path(job_dir) / "compiled_prompt.json"
    try:
        compiled = json.loads(compiled_path.read_text(encoding="utf-8"))
    except Exception:
        return "", 0.0
    if not isinstance(compiled, Mapping):
        return "", 0.0
    values: list[Any] = []
    summary = compiled.get("visual_brief_summary")
    if isinstance(summary, Mapping):
        values.append(summary.get("aspect_ratio"))
    brief = compiled.get("brief")
    if isinstance(brief, Mapping):
        constraints = brief.get("constraints")
        if isinstance(constraints, Mapping):
            values.append(constraints.get("aspect_ratio"))
    for value in values:
        label, ratio = _ratio_from_text(value)
        if ratio > 0:
            return label, ratio
    return "", 0.0


def _normalise_generated_image_to_exact_aspect(path: str, *, target_label: str, target_ratio: float) -> dict[str, Any]:
    source = Path(path).expanduser()
    if target_ratio <= 0 or not source.is_file():
        return {"status": "skipped", "reason": "no_exact_aspect"}
    with Image.open(source) as image:
        im = image.convert("RGB")
        width, height = im.size
        if height <= 0:
            return {"status": "skipped", "reason": "invalid_image_size"}
        source_ratio = width / height
        delta = abs(source_ratio - target_ratio)
        if delta <= 0.01:
            return {
                "status": "skipped",
                "reason": "already_matches",
                "target_aspect_ratio_label": target_label,
                "target_aspect_ratio": target_ratio,
                "source_width_px": width,
                "source_height_px": height,
                "source_aspect_ratio": source_ratio,
                "aspect_ratio_delta": delta,
            }
        if source_ratio > target_ratio:
            crop_w = max(1, int(round(height * target_ratio)))
            left = max(0, (width - crop_w) // 2)
            box = (left, 0, left + crop_w, height)
        else:
            crop_h = max(1, int(round(width / target_ratio)))
            top = max(0, (height - crop_h) // 2)
            box = (0, top, width, top + crop_h)
        cropped = im.crop(box)
        normalised = source.with_name(f"{source.stem}_aspect_{target_label.replace(':', 'x')}{source.suffix or '.png'}")
        cropped.save(normalised, "PNG")
    return {
        "status": "normalised",
        "policy": "center_crop_generated_preview_to_explicit_request_aspect",
        "source_path": str(source),
        "normalised_path": str(normalised),
        "target_aspect_ratio_label": target_label,
        "target_aspect_ratio": target_ratio,
        "source_width_px": width,
        "source_height_px": height,
        "source_aspect_ratio": source_ratio,
        "aspect_ratio_delta": delta,
        "crop_box": list(box),
    }


def _materialise_api_image(image: str, destination: Path) -> str:
    """Copy/download a provider image into the Image2 job candidates folder."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw = str(image or "").strip()
    if not raw:
        raise ValueError("image_gen provider returned an empty image field")
    if raw.startswith("data:image/"):
        header, b64_data = raw.split(",", 1)
        ext_match = re.match(r"data:image/([a-zA-Z0-9.+-]+);base64", header)
        ext = (ext_match.group(1) if ext_match else "png").replace("jpeg", "jpg")
        target = destination.with_suffix(f".{ext}")
        target.write_bytes(base64.b64decode(b64_data))
        return str(target)
    if raw.startswith(("http://", "https://")):
        suffix = Path(raw.split("?", 1)[0]).suffix.lower()
        target = destination.with_suffix(suffix if suffix in IMAGE_SUFFIXES else ".png")
        with urllib.request.urlopen(raw, timeout=120) as response:  # noqa: S310 - provider image URL
            target.write_bytes(response.read())
        return str(target)
    source = Path(raw).expanduser()
    if not source.is_file():
        raise FileNotFoundError(raw)
    suffix = source.suffix.lower() if source.suffix.lower() in IMAGE_SUFFIXES else ".png"
    target = destination.with_suffix(suffix)
    shutil.copy2(source, target)
    return str(target)


def run_image2_api_generation(
    *,
    job_dir: Path,
    prompt_text: str,
    environ: Mapping[str, str],
    source_files: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Generate pure text-to-image jobs through the configured image_gen API."""
    del environ
    root = Path(job_dir)
    candidates = root / "candidates"
    candidates.mkdir(parents=True, exist_ok=True)
    if _source_image_path(source_files):
        result = {
            "status": "unsupported_source_edit",
            "files": [],
            "link": "",
            "attempts": [{"attempt": 1, "error": "image2_api_runner_is_text_to_image_only"}],
            "provider": "image_gen",
        }
        (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
        return result

    aspect = _image2_api_aspect(root)
    started_at = _utc_now()
    stdout_path = candidates / "image2_api_generation.stdout.json"
    stderr_path = candidates / "image2_api_generation.stderr.log"
    try:
        from agent.image_gen_registry import get_provider
        from hermes_cli.config import load_config
        from hermes_cli.plugins import _ensure_plugins_discovered

        cfg = load_config()
        image_cfg = cfg.get("image_gen") if isinstance(cfg, Mapping) else None
        provider_name = str((image_cfg or {}).get("provider") or "").strip() if isinstance(image_cfg, Mapping) else ""
        model = str((image_cfg or {}).get("model") or "").strip() if isinstance(image_cfg, Mapping) else ""
        if not provider_name:
            raise RuntimeError("image_gen.provider is not configured for Image2 API generation")
        _ensure_plugins_discovered()
        provider = get_provider(provider_name)
        if provider is None:
            _ensure_plugins_discovered(force=True)
            provider = get_provider(provider_name)
        if provider is None:
            raise RuntimeError(f"image_gen.provider={provider_name!r} is not registered")
        kwargs = {"prompt": prompt_text, "aspect_ratio": aspect}
        if model:
            kwargs["model"] = model
        parsed = provider.generate(**kwargs)
        stdout_path.write_text(_safe_json(parsed), encoding="utf-8")
        if parsed.get("success") is not True:
            raise RuntimeError(str(parsed.get("error") or parsed))
        file_path = _materialise_api_image(str(parsed.get("image") or ""), candidates / f"image2_api_{int(time.time())}")
        exact_label, exact_ratio = _image2_exact_aspect(root)
        aspect_normalization = _normalise_generated_image_to_exact_aspect(
            file_path,
            target_label=exact_label,
            target_ratio=exact_ratio,
        )
        if aspect_normalization.get("status") == "normalised":
            file_path = str(aspect_normalization.get("normalised_path") or file_path)
        result = {
            "status": "saved",
            "files": [file_path],
            "link": "",
            "attempts": [{
                "attempt": 1,
                "runner": "image2_api",
                "provider": parsed.get("provider") or "image_gen",
                "model": parsed.get("model") or "",
                "aspect": aspect,
                "exact_aspect": exact_label,
                "aspect_normalization": aspect_normalization,
                "image": parsed.get("image") or "",
                "file": file_path,
                "started_at": started_at,
                "completed_at": _utc_now(),
            }],
            "provider": parsed.get("provider") or "image_gen",
            "model": parsed.get("model") or "",
            "title": "Image2 API text-to-image",
        }
    except Exception as exc:  # noqa: BLE001 - preserve evidence for live ops
        stderr_path.write_text(f"{exc.__class__.__name__}: {exc}", encoding="utf-8")
        result = {
            "status": "api_failed",
            "files": [],
            "link": "",
            "attempts": [{
                "attempt": 1,
                "runner": "image2_api",
                "aspect": aspect,
                "error": f"{exc.__class__.__name__}: {exc}",
                "started_at": started_at,
                "completed_at": _utc_now(),
            }],
            "provider": "image_gen",
        }
    (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
    return result


def _sha256_file(path: str | os.PathLike[str]) -> str:
    import hashlib

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dedupe_files(files: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(Path(item).expanduser()) for item in files if str(item).strip()))


def _contains_non_source_file(files: Sequence[str], source_sha256: str) -> bool:
    if not files:
        return False
    if not source_sha256:
        return True
    for file_path in files:
        try:
            if _sha256_file(file_path) != source_sha256:
                return True
        except OSError:
            continue
    return False


def _run_delayed_image_download(
    *,
    root: Path,
    env: Mapping[str, str],
    source_sha256: str,
    chatgpt_url: str,
    timeout: int,
) -> dict[str, Any]:
    delayed_dir = root / "candidates_delayed"
    delayed_dir.mkdir(parents=True, exist_ok=True)
    existing = {str(p) for p in delayed_dir.iterdir() if p.is_file()}
    sleep_seconds = float(env.get("IMAGE2_DELAYED_DOWNLOAD_SLEEP_SECONDS") or 60)
    if sleep_seconds > 0:
        time.sleep(sleep_seconds)
    cmd = [
        "opencli",
        "chatgpt",
        "image-download",
        "--all",
        "true",
        "--op",
        str(delayed_dir),
        "--timeout",
        str(env.get("IMAGE2_DELAYED_DOWNLOAD_TIMEOUT") or 180),
        "-f",
        "json",
    ]
    if chatgpt_url:
        cmd.extend(["--url", chatgpt_url])
    stdout_path = delayed_dir / "opencli.download.stdout.json"
    stderr_path = delayed_dir / "opencli.download.stderr.log"
    started_at = _utc_now()
    try:
        proc = subprocess.run(cmd, cwd=str(root), env=dict(env), text=True, capture_output=True, timeout=timeout)
        stdout_path.write_text(proc.stdout or "", encoding="utf-8")
        stderr_path.write_text(proc.stderr or "", encoding="utf-8")
        parsed = _extract_json(proc.stdout)
        saved = _saved_files_from_rows(parsed)
        discovered = [
            str(p)
            for p in sorted(delayed_dir.iterdir(), key=lambda item: item.stat().st_mtime)
            if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES and str(p) not in existing
        ]
        files = _dedupe_files(saved + discovered)
        if source_sha256:
            filtered: list[str] = []
            for file_path in files:
                try:
                    if _sha256_file(file_path) != source_sha256:
                        filtered.append(file_path)
                except OSError:
                    continue
            files = filtered
        return {
            "returncode": proc.returncode,
            "rows": parsed,
            "files": files,
            "link": _first_link(parsed),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "started_at": started_at,
            "completed_at": _utc_now(),
        }
    except Exception as exc:  # noqa: BLE001
        stderr_path.write_text(f"{exc.__class__.__name__}: {exc}", encoding="utf-8")
        return {
            "returncode": None,
            "rows": None,
            "files": [],
            "link": "",
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "error": f"{exc.__class__.__name__}: {exc}",
            "started_at": started_at,
            "completed_at": _utc_now(),
        }


def _base_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Build a minimized environment for OpenCLI image subprocesses.

    The Image2 worker may receive delivery credentials and unrelated profile
    secrets. OpenCLI generation only needs browser/profile/proxy plumbing, so
    pass an allowlisted environment instead of inheriting all of os.environ.
    """
    allowed_exact = {
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "PATH",
        "LANG",
        "LC_ALL",
        "SSH_AUTH_SOCK",
        "HERMES_HOME",
    }
    allowed_prefixes = (
        "OPENCLI_",
        "CHATGPT_",
        "CHROME_",
        "PLAYWRIGHT_",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    )
    merged: dict[str, str] = {}
    for source in (os.environ, environ):
        for key, value in dict(source).items():
            key_s = str(key)
            if key_s in allowed_exact or key_s.startswith(allowed_prefixes):
                merged[key_s] = str(value)
    home_local = str(Path.home() / ".local/bin")
    merged["PATH"] = f"{home_local}:{merged.get('PATH', os.environ.get('PATH', ''))}"
    merged.setdefault("HOME", str(Path.home()))
    merged.setdefault("OPENCLI_CHROME_CDP_GUIDANCE", "0")
    return merged




def _clip_title(value: str, limit: int = 48) -> str:
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip(" -_｜|：:")
    return cleaned[:limit].rstrip() if len(cleaned) > limit else cleaned


def build_opencli_window_title(*, job_dir: Path, prompt_text: str, environ: Mapping[str, str]) -> str:
    task_id = Path(job_dir).name or "img2"
    subject = ""
    for pattern in (r"主视觉对象[:：]\s*([^。；;\n]+)", r"主标题[「:\s：]+([^」；;\n]+)"):
        match = re.search(pattern, prompt_text or "")
        if match:
            subject = match.group(1).strip("「」 ：:")
            break
    explicit = str(environ.get("IMAGE2_OPENCLI_TITLE") or "").strip()
    parts = ["Image2", task_id]
    if subject:
        parts.append(subject)
    if explicit and explicit not in {"海报设计", "poster design", "Image2"} and explicit not in parts:
        parts.append(explicit)
    if len(parts) <= 2:
        parts.append("Image2任务")
    return _clip_title(" ".join(parts), 64)


def probe_opencli_browser_state(*, job_dir: Path, environ: Mapping[str, str], timeout: int = 60) -> dict[str, Any]:
    """Probe ChatGPT Images page via OpenCLI without sending a generation prompt."""
    root = Path(job_dir)
    root.mkdir(parents=True, exist_ok=True)
    cmd = ["opencli", "chatgpt", "image-capabilities", "-f", "json"]
    started_at = _utc_now()
    try:
        proc = subprocess.run(cmd, cwd=str(root), env=_base_env(environ), text=True, capture_output=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - fail closed into browser_state
        result = {
            "cdp_reachable": False,
            "active_url": "",
            "title": "",
            "probe_error": f"{exc.__class__.__name__}: {exc}",
            "started_at": started_at,
            "completed_at": _utc_now(),
        }
        (root / "browser_state.json").write_text(_safe_json(result), encoding="utf-8")
        return result
    parsed = _extract_json(proc.stdout)
    url = ""
    title = ""
    if isinstance(parsed, list):
        for row in parsed:
            if not isinstance(row, Mapping):
                continue
            if row.get("Category") == "page" and row.get("Name") == "url":
                url = str(row.get("Value") or "")
            if row.get("Category") == "page" and row.get("Name") == "title":
                title = str(row.get("Value") or "")
    result = {
        "cdp_reachable": proc.returncode == 0 and bool(url),
        "active_url": url,
        "title": title,
        "opencli_returncode": proc.returncode,
        "started_at": started_at,
        "completed_at": _utc_now(),
    }
    if proc.returncode != 0:
        result["probe_error"] = (proc.stderr or proc.stdout or "opencli image-capabilities failed")[-1000:]
    (root / "browser_state.json").write_text(_safe_json(result), encoding="utf-8")
    return result


def run_opencli_generation(
    *,
    job_dir: Path,
    prompt_text: str,
    environ: Mapping[str, str],
    source_files: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Generate a candidate through OpenCLI ChatGPT Images and persist logs.

    This function treats OpenCLI JSON status as data: exit code 0 with
    `blocked`/`failed` and no file is not success. If an aspect/size option blocks,
    it retries once without the aspect because the live ChatGPT UI is conditional.
    When immediate generation lands no usable file, it performs one delayed
    `image-download --all` sweep before declaring failure.
    """
    root = Path(job_dir)
    candidates = root / "candidates"
    candidates.mkdir(parents=True, exist_ok=True)
    env = _base_env(environ)
    timeout = int(env.get("IMAGE2_SUBPROCESS_TIMEOUT") or env.get("IMAGE2_OPENCLI_TIMEOUT") or 600)
    opencli_timeout = str(env.get("IMAGE2_OPENCLI_TIMEOUT") or 420)
    title = build_opencli_window_title(job_dir=root, prompt_text=prompt_text, environ=env)
    source_path = _source_image_path(source_files)
    source_sha256 = ""
    if source_path:
        try:
            source_sha256 = _sha256_file(source_path)
        except OSError:
            source_sha256 = ""
    requested_aspect = str(env.get("IMAGE2_OPENCLI_ASPECT") or env.get("IMAGE2_OPENCLI_SIZE") or "").strip()
    attempts: list[dict[str, Any]] = []
    existing_candidates = {str(p) for p in candidates.iterdir() if p.is_file()}

    aspect_values = [requested_aspect] if requested_aspect else [""]
    if requested_aspect:
        aspect_values.append("")

    for index, aspect in enumerate(aspect_values, start=1):
        cmd = ["opencli", "chatgpt", "image", "--title", title, "--op", str(candidates), "--timeout", opencli_timeout, "-f", "json"]
        if aspect:
            cmd.extend(["--aspect", aspect])
        if source_path:
            cmd.extend(["--file", source_path])
        cmd.append(str(prompt_text))
        started_at = _utc_now()
        stdout_path = candidates / f"opencli.attempt{index}.stdout.json"
        stderr_path = candidates / f"opencli.attempt{index}.stderr.log"
        try:
            proc = subprocess.run(cmd, cwd=str(root), env=env, text=True, capture_output=True, timeout=timeout)
            stdout_path.write_text(proc.stdout or "", encoding="utf-8")
            stderr_path.write_text(proc.stderr or "", encoding="utf-8")
            parsed = _extract_json(proc.stdout)
            saved = _saved_files_from_rows(parsed)
            discovered = [str(p) for p in sorted(candidates.iterdir(), key=lambda item: item.stat().st_mtime) if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES and str(p) not in existing_candidates]
            saved = _dedupe_files(saved + discovered)
            attempt = {
                "attempt": index,
                "aspect": aspect,
                "returncode": proc.returncode,
                "rows": parsed,
                "files": saved,
                "link": _first_link(parsed),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "started_at": started_at,
                "completed_at": _utc_now(),
            }
        except Exception as exc:  # noqa: BLE001 - preserve evidence and continue/fail
            stderr_path.write_text(f"{exc.__class__.__name__}: {exc}", encoding="utf-8")
            attempt = {
                "attempt": index,
                "aspect": aspect,
                "returncode": None,
                "rows": None,
                "files": [],
                "link": "",
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "error": f"{exc.__class__.__name__}: {exc}",
                "started_at": started_at,
                "completed_at": _utc_now(),
            }
        attempts.append(attempt)
        if attempt["files"] and _contains_non_source_file(attempt["files"], source_sha256):
            result_status = "saved" if attempt.get("returncode") == 0 else "saved_with_nonzero_exit"
            result = {"status": result_status, "files": attempt["files"], "link": attempt.get("link") or "", "attempts": attempts, "source_file": source_path, "title": title}
            (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
            return result
        if not aspect:
            break

    delayed_attempt = _run_delayed_image_download(
        root=root,
        env=env,
        source_sha256=source_sha256,
        chatgpt_url=_first_link(attempts[-1].get("rows") if attempts else None),
        timeout=timeout,
    )
    attempts.append({"attempt": "delayed_download", **delayed_attempt})
    if delayed_attempt.get("files"):
        result = {
            "status": "saved_delayed",
            "files": delayed_attempt.get("files") or [],
            "link": delayed_attempt.get("link") or _first_link(attempts[-2].get("rows") if len(attempts) > 1 else None),
            "attempts": attempts,
            "source_file": source_path,
            "title": title,
        }
        (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
        return result

    result = {"status": "no_file", "files": [], "link": _first_link(attempts[-2].get("rows") if len(attempts) > 1 else None), "attempts": attempts, "source_file": source_path, "title": title}
    (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
    return result


def run_playwright_cdp_generation(
    *,
    job_dir: Path,
    prompt_text: str,
    environ: Mapping[str, str],
    source_files: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Generate via Playwright CDP to a visible Chrome browser with ChatGPT.

    Uses playwright_chatgpt_cli.py which connects to an existing Chrome at
    CHATGPT_BROWSER_CDP_URL (default localhost:9222), sends the prompt
    through ChatGPT UI, and downloads generated images.
    """
    root = Path(job_dir)
    candidates = root / "candidates"
    candidates.mkdir(parents=True, exist_ok=True)
    env = _base_env(environ)

    cdp_url = str(env.get("CHATGPT_BROWSER_CDP_URL") or env.get("OPENCLI_CDP_URL") or "http://localhost:9222")
    timeout = int(env.get("IMAGE2_SUBPROCESS_TIMEOUT") or env.get("IMAGE2_OPENCLI_TIMEOUT") or 600)
    source_path = _source_image_path(source_files)

    script_path = Path(__file__).parent / "playwright_chatgpt_cli.py"

    cmd = [
        sys.executable,
        str(script_path),
        "--prompt", prompt_text,
        "--output", str(candidates),
        "--cdp-url", cdp_url,
        "--timeout", str(timeout),
        "--json",
    ]
    if source_path:
        cmd.extend(["--file", source_path])

    started_at = _utc_now()
    try:
        proc = subprocess.run(cmd, cwd=str(root), env=env, text=True, capture_output=True, timeout=timeout + 60)
        (candidates / "cdp_generation.stdout.json").write_text(proc.stdout or "", encoding="utf-8")
        (candidates / "cdp_generation.stderr.log").write_text(proc.stderr or "", encoding="utf-8")
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "files": [], "attempts": [{"attempt": 1, "error": "cdp_generation_timeout"}]}
    except Exception as exc:
        return {"status": "error", "files": [], "attempts": [{"attempt": 1, "error": f"{exc.__class__.__name__}: {exc}"}]}

    try:
        cdp_result = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        cdp_result = {"status": "parse_error", "stdout": proc.stdout[:500]}

    if cdp_result.get("status") != "pass":
        return {"status": "cdp_failed", "reason": cdp_result.get("reason", "unknown"), "files": [], "cdp_result": cdp_result}

    files: list[dict[str, Any]] = []
    for d in cdp_result.get("downloaded") or []:
        path_str = d.get("path", "")
        if path_str and Path(path_str).is_file():
            files.append({"path": path_str, "sha256": d.get("sha256", ""), "size": d.get("size", 0)})

    result = {"status": "saved" if files else "no_file", "files": files, "link": "", "attempts": [{"attempt": 1, "cdp": cdp_result}]}
    (root / "generation_result.json").write_text(_safe_json(result), encoding="utf-8")
    return result
