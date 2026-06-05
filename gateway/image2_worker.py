"""Hermes-owned Feishu Image2 worker entrypoint."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gateway.image2_browser_preflight import BROWSER_STATE_ENV, evaluate_browser_preflight
from gateway.image2_candidate_gate import evaluate_candidate_gate
from gateway.image2_cloud_delivery import publish_print_package_to_cloudflare
from gateway.image2_delivery_contract import evaluate_delivery_contract
from gateway.image2_feishu_delivery import send_feishu_files_from_print_package, send_feishu_image_from_contract, send_feishu_text_and_verify
from gateway.image2_feishu_ingress import image2_task_status_card_message
from gateway.image2_generation import probe_opencli_browser_state, run_image2_api_generation, run_opencli_generation
from gateway.image2_print import package_flat_print_outputs, reconcile_print_spec_to_approved_orientation
from gateway.image2_print_reconstruction import reconstruct_print_source_with_chatgpt
from gateway.image2_print_visual_gate import evaluate_print_visual_gate
from gateway.image2_review_gate import evaluate_review_gate
from gateway.image2_store import Image2JobStore
from gateway.image2_visual_reviewer import review_candidate_image

LIVE_ENABLE_ENV = "IMAGE2_WORKER_LIVE_ENABLED"
BROWSER_ENV_OPTIONS = ("OPENCLI_CDP_URL", "CHATGPT_BROWSER_CDP_URL", "OPENCLI_CHROME_CDP_GUIDANCE", BROWSER_STATE_ENV)
REVIEWER_ENV_OPTIONS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "IMAGE2_REVIEWER_PROVIDER")

Generator = Callable[..., dict[str, Any]]
Reviewer = Callable[..., dict[str, Any]]
DeliverySender = Callable[..., dict[str, Any]]
PrintPackager = Callable[..., dict[str, Any]]
FileDeliverySender = Callable[..., dict[str, Any]]
PrintReconstructor = Callable[..., dict[str, Any]]
CloudDeliveryPublisher = Callable[..., dict[str, Any]]
LinkDeliverySender = Callable[..., dict[str, Any]]
StatusDeliverySender = Callable[..., dict[str, Any]]


FEISHU_IM_FILE_UPLOAD_MAX_BYTES_DEFAULT = 30_000_000


def _int_env(environ: Mapping[str, str], key: str, default: int) -> int:
    try:
        return int(str(environ.get(key, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def _candidate_transfer_dpis(environ: Mapping[str, str], original_dpi: int) -> list[int]:
    raw = str(environ.get("IMAGE2_PRINT_FEISHU_TRANSFER_DPI_CANDIDATES") or "120,100,96,90,80,72")
    dpis: list[int] = []
    for part in raw.split(","):
        try:
            dpi = int(part.strip())
        except ValueError:
            continue
        if dpi > 0 and dpi < original_dpi and dpi not in dpis:
            dpis.append(dpi)
    return dpis


def _build_print_delivery_files(
    *,
    package_result: Mapping[str, Any],
    job_dir: Path,
    approved_path: Path,
    print_request: Mapping[str, Any],
    environ: Mapping[str, str],
    packager: PrintPackager,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Choose Feishu-deliverable print files, falling back when flat PSD exceeds upload limits."""
    max_bytes = _int_env(environ, "FEISHU_IM_FILE_UPLOAD_MAX_BYTES", FEISHU_IM_FILE_UPLOAD_MAX_BYTES_DEFAULT)
    files: list[dict[str, str]] = []
    meta: dict[str, Any] = {"max_file_upload_bytes": max_bytes, "psd_delivery_mode": "original"}

    skipped_oversize: list[dict[str, Any]] = []
    base_pdf = Path(str(package_result.get("pdf_path") or ""))
    if base_pdf.is_file():
        if base_pdf.stat().st_size <= max_bytes:
            files.append({"path": str(base_pdf), "file_name": base_pdf.name})
        else:
            skipped_oversize.append({"kind": "pdf", "path": str(base_pdf), "size": base_pdf.stat().st_size})

    base_highres = Path(str(package_result.get("highres_path") or ""))
    if base_highres.is_file() and base_highres.stat().st_size <= max_bytes:
        files.append({"path": str(base_highres), "file_name": base_highres.name})
    elif base_highres.is_file():
        skipped_oversize.append({"kind": "highres", "path": str(base_highres), "size": base_highres.stat().st_size})

    psd_path = Path(str(package_result.get("psd_path") or ""))
    if not psd_path.is_file():
        meta["psd_delivery_mode"] = "missing"
        meta["skipped_oversize"] = skipped_oversize
        return files, meta

    psd_size = psd_path.stat().st_size
    meta["original_psd_path"] = str(psd_path)
    meta["original_psd_size"] = psd_size
    meta["skipped_oversize"] = skipped_oversize
    if psd_size <= max_bytes:
        files.append({"path": str(psd_path), "file_name": psd_path.name})
        return files, meta

    spec = dict(print_request.get("spec") or {})
    original_dpi = int(spec.get("dpi") or package_result.get("dpi") or 150)
    meta["psd_delivery_mode"] = "oversize_no_fallback"
    for dpi in _candidate_transfer_dpis(environ, original_dpi):
        fallback_spec = dict(spec)
        fallback_spec.pop("target_width_px", None)
        fallback_spec.pop("target_height_px", None)
        fallback_spec["dpi"] = dpi
        fallback_dir = job_dir / f"print_transfer_{dpi}dpi"
        fallback = packager(job_dir=fallback_dir, approved_image_path=approved_path, spec=fallback_spec, environ=dict(environ))
        fallback_psd = Path(str(fallback.get("psd_path") or ""))
        if fallback.get("status") == "pass" and fallback_psd.is_file() and fallback_psd.stat().st_size <= max_bytes:
            if base_highres.is_file() and base_highres.stat().st_size > max_bytes:
                fallback_highres = Path(str(fallback.get("highres_path") or ""))
                if fallback_highres.is_file() and fallback_highres.stat().st_size <= max_bytes:
                    files.append({"path": str(fallback_highres), "file_name": fallback_highres.name})
            files.append({"path": str(fallback_psd), "file_name": fallback_psd.name})
            meta.update({
                "psd_delivery_mode": "transfer_fallback",
                "transfer_psd_path": str(fallback_psd),
                "transfer_psd_size": fallback_psd.stat().st_size,
                "transfer_psd_dpi": dpi,
            })
            return files, meta
    return files, meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hermes-owned Image2 worker")
    parser.add_argument("--db", required=True)
    parser.add_argument("--runtime-root", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--task-id", required=True)
    return parser


def _enabled(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _has_any(environ: Mapping[str, str], keys: Sequence[str]) -> bool:
    return any(str(environ.get(key) or "").strip() for key in keys)


def missing_live_preflight(environ: Mapping[str, str]) -> list[str]:
    """Return missing non-secret live-generation gates without exposing values."""
    return missing_generation_preflight(environ, needs_browser=True)


def missing_generation_preflight(environ: Mapping[str, str], *, needs_browser: bool) -> list[str]:
    """Return missing live-generation gates for the selected generation lane."""
    missing: list[str] = []
    if not _enabled(environ.get(LIVE_ENABLE_ENV)):
        missing.append(f"{LIVE_ENABLE_ENV}=1")
    if needs_browser and not _has_any(environ, BROWSER_ENV_OPTIONS):
        missing.append("OPENCLI_CDP_URL or CHATGPT_BROWSER_CDP_URL")
    if not _has_any(environ, REVIEWER_ENV_OPTIONS):
        missing.append("GEMINI_API_KEY or GOOGLE_API_KEY or IMAGE2_REVIEWER_PROVIDER")
    return missing


def _uses_image2_api_generation(source_files: Sequence[Any]) -> bool:
    """Pure text-to-image jobs use Image2 API even when CDP is configured."""
    return not bool(source_files)


def _select_generation_runner(
    *,
    source_files: Sequence[Any],
    environ: Mapping[str, str],
    injected: Generator | None = None,
) -> tuple[str, Generator]:
    if injected is not None:
        return "injected", injected
    if _uses_image2_api_generation(source_files):
        return "image2_api", run_image2_api_generation
    if environ.get("CHATGPT_BROWSER_CDP_URL") or environ.get("OPENCLI_CDP_URL"):
        from gateway.image2_generation import run_playwright_cdp_generation

        return "playwright_cdp", run_playwright_cdp_generation
    return "opencli", run_opencli_generation


def _safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return dict(value) if isinstance(value, Mapping) else {}


def _prompt_artifacts(job: Mapping[str, Any], runtime_root: Path) -> dict[str, Any]:
    task_id = str(job.get("task_id") or "")
    job_dir = Path(str(job.get("job_dir") or runtime_root / task_id)).expanduser()
    return {
        "job_dir": job_dir,
        "prompt_txt": job_dir / "prompt.txt",
        "compiled_prompt_json": job_dir / "compiled_prompt.json",
        "brief_json": job_dir / "brief.json",
        "message_json": job_dir / "message.json",
    }


def _read_artifacts(job: Mapping[str, Any], runtime_root: Path) -> dict[str, Any]:
    artifacts = _prompt_artifacts(job, runtime_root)
    prompt_path: Path = artifacts["prompt_txt"]
    if not prompt_path.is_file():
        raise FileNotFoundError(str(prompt_path))
    prompt_text = prompt_path.read_text(encoding="utf-8")
    if not prompt_text.strip():
        raise ValueError(f"empty prompt artifact: {prompt_path}")
    compiled = _load_json(artifacts["compiled_prompt_json"])
    message = _load_json(artifacts["message_json"])
    return {
        "job_dir": str(artifacts["job_dir"]),
        "prompt_text": prompt_text,
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
        "compiled_prompt": compiled,
        "message": message,
        "prompt_artifacts": {key: str(value) for key, value in artifacts.items() if key != "job_dir"},
    }


def _source_files(job_dir: Path) -> list[Any]:
    path = job_dir / "source_manifest.json"
    if not path.is_file():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, list) else [value]


def _write_worker_result(job_dir: Path, payload: Mapping[str, Any]) -> None:
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "worker_result.json").write_text(_safe_json(dict(payload)), encoding="utf-8")


def _terminal_failure(
    *,
    store: Image2JobStore,
    task_id: str,
    worker_id: str,
    job_dir: Path,
    reason: str,
    last_error: str,
    extra: Mapping[str, Any] | None = None,
    exit_code: int = 3,
) -> dict[str, Any]:
    row = store.mark_failed_final(task_id=task_id, worker_id=worker_id, last_error=last_error) or {}
    result = {
        "task_id": task_id,
        "worker_id": worker_id,
        "status": "failed_final",
        "reason": reason,
        "last_error": last_error,
        "exit_code": exit_code,
        "db_status": row.get("status"),
    }
    if extra:
        result.update(dict(extra))
    _write_worker_result(job_dir, result)
    return result


def _terminal_success(
    *,
    store: Image2JobStore,
    task_id: str,
    worker_id: str,
    job_dir: Path,
    payload: Mapping[str, Any],
    reason: str = "Feishu native image read-back verified",
) -> dict[str, Any]:
    row = store.mark_readback_verified(task_id=task_id, worker_id=worker_id) or {}
    result = {
        "task_id": task_id,
        "worker_id": worker_id,
        "status": "readback_verified",
        "reason": reason,
        "exit_code": 0,
        "db_status": row.get("status"),
    }
    result.update(dict(payload))
    _write_worker_result(job_dir, result)
    return result


def _ensure_browser_state(job_dir: Path, env: Mapping[str, str]) -> None:
    if any((job_dir / name).is_file() for name in ("browser_state.json", "browser_preflight_input.json")):
        return
    env_path = str(env.get(BROWSER_STATE_ENV) or "").strip()
    if env_path and Path(env_path).expanduser().is_file():
        return
    if _enabled(env.get("IMAGE2_SKIP_OPENCLI_BROWSER_PROBE")):
        return
    probe_opencli_browser_state(job_dir=job_dir, environ=env, timeout=int(env.get("IMAGE2_BROWSER_PROBE_TIMEOUT") or 60))


def _run_candidate_gate(job_dir: Path, claimed: Mapping[str, Any]) -> dict[str, Any]:
    return evaluate_candidate_gate(job_dir=job_dir, generated_after=claimed.get("claimed_at") or claimed.get("created_at"))


def _feishu_reply_target(message: Mapping[str, Any]) -> str:
    reply_to = str(message.get("feishu_message_id") or "")
    return reply_to if reply_to.startswith("om_") else ""


def _send_status_card(
    *,
    sender: StatusDeliverySender | None,
    env: Mapping[str, str],
    message: Mapping[str, Any],
    task_id: str,
    status: str,
    title: str,
    summary: str,
    extra_lines: Sequence[str] | None = None,
) -> dict[str, Any]:
    chat_id = str(message.get("chat_id") or "")
    if not chat_id or not env.get("FEISHU_APP_ID") or not env.get("FEISHU_APP_SECRET"):
        return {"verified": False, "skipped": True, "reason": "missing_feishu_delivery_context"}
    text = image2_task_status_card_message(
        task_id=str(task_id),
        status=status,
        title=title,
        summary=summary,
        request_text=str(message.get("text") or ""),
        extra_lines=extra_lines,
    )
    delivery = sender or send_feishu_text_and_verify
    try:
        return delivery(
            text=text,
            chat_id=chat_id,
            reply_to=_feishu_reply_target(message),
            expected_substrings=[str(task_id), title],
            environ=env,
        )
    except Exception:
        return {"verified": False, "error": f"status_card_failed"}


def run_worker(
    *,
    db_path: Path,
    runtime_root: Path,
    task_id: str,
    worker_id: str,
    environ: Mapping[str, str] | None = None,
    generator: Generator | None = None,
    reviewer: Reviewer | None = None,
    delivery_sender: DeliverySender | None = None,
    print_packager: PrintPackager | None = None,
    file_delivery_sender: FileDeliverySender | None = None,
    print_reconstructor: PrintReconstructor | None = None,
    cloud_delivery_publisher: CloudDeliveryPublisher | None = None,
    link_delivery_sender: LinkDeliverySender | None = None,
    status_delivery_sender: StatusDeliverySender | None = None,
) -> dict[str, Any]:
    """Claim, generate, gate, review, deliver/read-back, or package approved print finals."""
    env = dict(environ if environ is not None else os.environ)
    runtime = Path(runtime_root)
    store = Image2JobStore(db_path=Path(db_path), runtime_root=runtime)
    claimed = store.claim_task(task_id=str(task_id), worker_id=str(worker_id))
    if not claimed:
        return {"task_id": str(task_id), "worker_id": str(worker_id), "status": "not_claimed", "reason": "task_not_claimable", "exit_code": 1}

    status_reports: list[dict[str, Any]] = []
    fallback_job_dir = runtime / str(task_id)
    try:
        artifact_info = _read_artifacts(claimed, runtime)
    except Exception as exc:
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=Path(str(claimed.get("job_dir") or fallback_job_dir)),
            reason="missing_prompt_artifact",
            last_error=f"missing_prompt_artifact: {exc}",
            exit_code=2,
        )

    job_dir = Path(str(artifact_info["job_dir"]))
    prompt_text = str(artifact_info["prompt_text"])
    prompt_common = {
        "prompt_sha256": artifact_info["prompt_sha256"],
        "prompt_excerpt": prompt_text[:240],
        "prompt_artifacts": artifact_info["prompt_artifacts"],
    }

    message_for_print = dict(artifact_info.get("message") or _load_json(job_dir / "message.json"))
    print_request = message_for_print.get("print_request") if isinstance(message_for_print.get("print_request"), Mapping) else None
    if print_request:
        if not env.get("FEISHU_APP_ID") or not env.get("FEISHU_APP_SECRET"):
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="delivery_preflight_missing",
                last_error="delivery_preflight_missing: FEISHU_APP_ID / FEISHU_APP_SECRET are required",
                extra={"print_request": print_request, **prompt_common},
                exit_code=6,
            )
        approved_path = Path(str(print_request.get("approved_image_path") or ""))
        expected_approved_sha = str(print_request.get("approved_image_sha256") or "")
        if not approved_path.is_file() or not expected_approved_sha:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_approved_source_missing",
                last_error="print_approved_source_missing: approved image path or sha256 missing",
                extra={"print_request": print_request, **prompt_common},
                exit_code=6,
            )
        actual_approved_sha = hashlib.sha256(approved_path.read_bytes()).hexdigest()
        if actual_approved_sha != expected_approved_sha:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_approved_source_sha_mismatch",
                last_error="print_approved_source_sha_mismatch: approved image bytes changed after preview read-back",
                extra={"print_request": print_request, "approved_sha256_actual": actual_approved_sha, **prompt_common},
                exit_code=6,
            )
        original_print_request = dict(print_request)
        adjusted_spec = reconcile_print_spec_to_approved_orientation(
            dict(print_request.get("spec") or {}),
            approved_image_path=approved_path,
            request_text=str(message_for_print.get("text") or ""),
            tolerance=float(env.get("IMAGE2_PRINT_ASPECT_RATIO_TOLERANCE") or 0.03),
        )
        if adjusted_spec != dict(print_request.get("spec") or {}):
            print_request = dict(print_request)
            print_request["spec"] = adjusted_spec
            print_request["orientation_adjustment"] = adjusted_spec.get("orientation_adjustment", "")
            print_request["original_print_request"] = original_print_request
        store.mark_status(task_id=str(task_id), status="reconstructing_print_source", worker_id=str(worker_id), last_error=None)
        reconstructor = print_reconstructor or reconstruct_print_source_with_chatgpt
        try:
            reconstruction_result = reconstructor(
                job_dir=job_dir,
                approved_image_path=approved_path,
                approved_sha256=expected_approved_sha,
                print_request=print_request,
                prompt_text=prompt_text,
                environ=env,
            )
        except Exception as exc:  # noqa: BLE001
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_reconstruction_failed",
                last_error=f"print_reconstruction_failed: {exc.__class__.__name__}: {exc}",
                extra={"print_request": print_request, **prompt_common},
                exit_code=6,
            )
        (job_dir / "print" / "reports").mkdir(parents=True, exist_ok=True)
        (job_dir / "print" / "reports" / "reconstruction_result.json").write_text(_safe_json(reconstruction_result), encoding="utf-8")
        if reconstruction_result.get("status") != "pass":
            allow_approved_source_packaging = str(env.get("IMAGE2_PRINT_ALLOW_APPROVED_SOURCE_PACKAGING") or "0").strip().lower() in {"1", "true", "yes", "on"}
            if allow_approved_source_packaging:
                reconstruction_result = {
                    "status": "pass",
                    "mode": "approved_source_fallback_after_reconstruction_failed",
                    "reason": str(reconstruction_result.get("reason") or reconstruction_result.get("status")),
                    "image_path": str(approved_path),
                    "image_sha256": expected_approved_sha,
                    "approved_image_path": str(approved_path),
                    "approved_sha256": expected_approved_sha,
                    "failed_reconstruction": reconstruction_result,
                }
                (job_dir / "print" / "reports" / "reconstruction_result.json").write_text(_safe_json(reconstruction_result), encoding="utf-8")
            else:
                return _terminal_failure(
                    store=store,
                    task_id=str(task_id),
                    worker_id=str(worker_id),
                    job_dir=job_dir,
                    reason="print_reconstruction_failed",
                    last_error="print_reconstruction_failed: " + str(reconstruction_result.get("reason") or reconstruction_result.get("status")),
                    extra={"print_request": print_request, "print_reconstruction": reconstruction_result, **prompt_common},
                    exit_code=6,
                )
        print_source_path = Path(str(reconstruction_result.get("image_path") or ""))
        expected_print_source_sha = str(reconstruction_result.get("image_sha256") or "")
        if not print_source_path.is_file() or not expected_print_source_sha:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_reconstruction_missing_output",
                last_error="print_reconstruction_missing_output: ChatGPT reconstruction did not return a local image path and sha256",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, **prompt_common},
                exit_code=6,
            )
        actual_print_source_sha = hashlib.sha256(print_source_path.read_bytes()).hexdigest()
        if actual_print_source_sha != expected_print_source_sha:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_reconstruction_sha_mismatch",
                last_error="print_reconstruction_sha_mismatch: reconstructed image bytes changed before packaging",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_source_sha256_actual": actual_print_source_sha, **prompt_common},
                exit_code=6,
            )
        allow_approved_source_packaging = str(env.get("IMAGE2_PRINT_ALLOW_APPROVED_SOURCE_PACKAGING") or "0").strip().lower() in {"1", "true", "yes", "on"}
        if actual_print_source_sha == expected_approved_sha and not allow_approved_source_packaging:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_reconstruction_failed",
                last_error="print_reconstruction_failed: source_sha_match",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, **prompt_common},
                exit_code=6,
            )
        store.mark_status(task_id=str(task_id), status="packaging_print_files", worker_id=str(worker_id), last_error=None)
        print_spec = dict(print_request.get("spec") or {})
        for key in ("approved_task_id", "source_task_id", "parent_task_id", "feishu_image_message_id", "chatgpt_url"):
            value = print_request.get(key)
            if value and not print_spec.get(key):
                print_spec[key] = value
        try:
            packager = print_packager or package_flat_print_outputs
            package_result = packager(
                job_dir=job_dir,
                approved_image_path=print_source_path,
                spec=print_spec,
                environ=env,
            )
        except Exception as exc:  # noqa: BLE001
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_package_failed",
                last_error=f"print_package_failed: {exc.__class__.__name__}: {exc}",
                extra={"print_request": print_request, **prompt_common},
                exit_code=6,
            )
        (job_dir / "print" / "reports").mkdir(parents=True, exist_ok=True)
        (job_dir / "print" / "reports" / "package_report.json").write_text(_safe_json(package_result), encoding="utf-8")
        package_source_sha = str(package_result.get("approved_sha256") or "")
        if package_source_sha != expected_print_source_sha:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_package_source_sha_mismatch",
                last_error="print_package_source_sha_mismatch: package did not use ChatGPT reconstructed bytes",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, **prompt_common},
                exit_code=6,
            )
        if package_result.get("status") != "pass":
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_package_rejected",
                last_error="print_package_rejected: " + str(package_result.get("reason") or package_result.get("status")),
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, **prompt_common},
                exit_code=6,
            )
        print_visual_gate = evaluate_print_visual_gate(
            job_dir=job_dir,
            approved_image_path=approved_path,
            print_source_path=print_source_path,
            package_result=package_result,
            reconstruction_result=reconstruction_result,
            tolerance=float(env.get("IMAGE2_PRINT_VISUAL_ASPECT_TOLERANCE") or env.get("IMAGE2_PRINT_ASPECT_RATIO_TOLERANCE") or 0.03),
        )
        if print_visual_gate.get("status") != "pass":
            reasons = ", ".join(str(reason) for reason in print_visual_gate.get("reasons", []))
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_visual_gate_rejected",
                last_error="print_visual_gate_rejected: " + reasons,
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, **prompt_common},
                exit_code=6,
            )
        try:
            store.mark_status(task_id=str(task_id), status="publishing_print_download", worker_id=str(worker_id), last_error=None)
            publisher = cloud_delivery_publisher or publish_print_package_to_cloudflare
            cloud_delivery = publisher(package_result=package_result, job_dir=job_dir, environ=env)
        except Exception as exc:  # noqa: BLE001
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_cloud_delivery_failed",
                last_error=f"print_cloud_delivery_failed: {exc.__class__.__name__}: {exc}",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, **prompt_common},
                exit_code=6,
            )
        (job_dir / "print" / "reports").mkdir(parents=True, exist_ok=True)
        (job_dir / "print" / "reports" / "cloudflare_delivery.json").write_text(_safe_json(cloud_delivery), encoding="utf-8")
        if cloud_delivery.get("verified") is not True or cloud_delivery.get("status") != "verified":
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_cloud_delivery_verification_failed",
                last_error="print_cloud_delivery_verification_failed: expected HTTP 200 download with matching SHA256",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, "cloud_delivery": cloud_delivery, **prompt_common},
                exit_code=6,
            )

        url = str(cloud_delivery.get("url") or "")
        zip_sha = str(cloud_delivery.get("sha256") or "")
        zip_size = int(cloud_delivery.get("size") or 0)
        notice_text = url
        try:
            store.mark_status(task_id=str(task_id), status="sending_print_download_link", worker_id=str(worker_id), last_error=None)
            sender = link_delivery_sender or send_feishu_text_and_verify
            reply_to = str(message_for_print.get("root_id") or message_for_print.get("thread_id") or message_for_print.get("feishu_message_id") or "")
            if reply_to and not reply_to.startswith("om_"):
                fallback_reply_to = str(message_for_print.get("feishu_message_id") or "")
                reply_to = fallback_reply_to if fallback_reply_to.startswith("om_") else ""
            link_notice = sender(
                text=notice_text,
                chat_id=str(message_for_print.get("chat_id") or ""),
                reply_to=reply_to,
                expected_substrings=[url],
                environ=env,
            )
        except Exception as exc:  # noqa: BLE001
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_link_notice_failed",
                last_error=f"print_link_notice_failed: {exc.__class__.__name__}: {exc}",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, "cloud_delivery": cloud_delivery, **prompt_common},
                exit_code=6,
            )
        delivery_report = {"verified": link_notice.get("verified") is True, "mode": "cloudflare_link_notice", "cloud_delivery": cloud_delivery, "link_notice": link_notice}
        # For print finals, the user-facing Feishu message must contain only
        # the Cloudflare download URL. Keep SHA/manifest details in reports.
        delivery_report["status_cards"] = status_reports
        (job_dir / "print" / "reports" / "delivery_report.json").write_text(_safe_json(delivery_report), encoding="utf-8")
        if delivery_report.get("verified") is not True:
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="print_link_notice_readback_failed",
                last_error="print_link_notice_readback_failed: expected verified Feishu text read-back containing download URL and SHA256",
                extra={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, "print_delivery": delivery_report, **prompt_common},
                exit_code=6,
            )
        return _terminal_success(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            payload={"print_request": print_request, "print_reconstruction": reconstruction_result, "print_package": package_result, "print_visual_gate": print_visual_gate, "print_delivery": delivery_report, **prompt_common},
            reason="Cloudflare print download and Feishu link notice read-back verified",
        )

    source_files = _source_files(job_dir)
    uses_api_generation = _uses_image2_api_generation(source_files)
    missing = missing_generation_preflight(env, needs_browser=not uses_api_generation)
    if missing:
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="fail_closed_missing_generation_preflight",
            last_error="fail_closed_missing_generation_preflight: " + ", ".join(missing),
            extra={"missing_preflight": missing, **prompt_common},
            exit_code=3,
        )

    browser_preflight: dict[str, Any] = {"status": "skipped", "reason": "image2_api_text_to_image"} if uses_api_generation else {}
    if not uses_api_generation:
        _ensure_browser_state(job_dir, env)
        browser_preflight = evaluate_browser_preflight(job_dir=job_dir, environ=env)
        if browser_preflight.get("status") != "pass":
            reasons = ", ".join(str(reason) for reason in browser_preflight.get("reasons", []))
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="browser_preflight_failed",
                last_error="browser_preflight_failed: " + reasons,
                extra={"browser_preflight": browser_preflight, **prompt_common},
                exit_code=4,
            )

    candidate_gate = _run_candidate_gate(job_dir, claimed)
    generation_result: dict[str, Any] | None = None
    if candidate_gate.get("status") == "no_candidates":
        if not env.get("FEISHU_APP_ID") or not env.get("FEISHU_APP_SECRET"):
            return _terminal_failure(
                store=store,
                task_id=str(task_id),
                worker_id=str(worker_id),
                job_dir=job_dir,
                reason="delivery_preflight_missing",
                last_error="delivery_preflight_missing: FEISHU_APP_ID / FEISHU_APP_SECRET are required before generation",
                extra={"browser_preflight": browser_preflight, "candidate_gate": candidate_gate, "delivery_preflight": {"status": "fail", "missing": ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]}, **prompt_common},
                exit_code=6,
            )
        store.mark_status(task_id=str(task_id), status="generating", worker_id=str(worker_id), last_error=None)
        generation_lane, generation_runner = _select_generation_runner(
            source_files=source_files,
            environ=env,
            injected=generator,
        )
        generation_result = generation_runner(
            job_dir=job_dir,
            prompt_text=prompt_text,
            environ=env,
            source_files=source_files,
        )
        generation_result.setdefault("generation_lane", generation_lane)
        (job_dir / "generation_result.json").write_text(_safe_json(generation_result), encoding="utf-8")
        candidate_gate = _run_candidate_gate(job_dir, claimed)

    if candidate_gate.get("status") == "no_candidates":
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="candidate_gate_no_candidates",
            last_error="candidate_gate_no_candidates: generation produced no fresh candidate image",
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, **prompt_common},
            exit_code=5,
        )
    if candidate_gate.get("status") == "rejected":
        rejected_reasons = sorted({reason for decision in candidate_gate.get("decisions", []) for reason in decision.get("reasons", [])})
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="candidate_gate_rejected",
            last_error="candidate_gate_rejected: " + ", ".join(rejected_reasons),
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, **prompt_common},
            exit_code=5,
        )
    if candidate_gate.get("status") != "pass":
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="candidate_gate_error",
            last_error=f"candidate_gate_error: unexpected status {candidate_gate.get('status')}",
            extra={"browser_preflight": browser_preflight, "candidate_gate": candidate_gate, **prompt_common},
            exit_code=5,
        )

    accepted = candidate_gate.get("accepted")
    review_runner = reviewer or review_candidate_image
    review_result = review_runner(job_dir=job_dir, candidate=accepted, prompt_text=prompt_text, environ=env)
    if not (job_dir / "review_result.json").is_file():
        (job_dir / "review_result.json").write_text(_safe_json(review_result), encoding="utf-8")
    review_gate = evaluate_review_gate(job_dir=job_dir, candidate=accepted, review_result=review_result)
    if review_gate.get("status") != "pass":
        reasons = ", ".join(str(reason) for reason in review_gate.get("reasons", []))
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="review_gate_rejected",
            last_error="review_gate_rejected: " + reasons,
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, "review_gate": review_gate, **prompt_common},
            exit_code=5,
        )

    message = dict(artifact_info.get("message") or _load_json(job_dir / "message.json"))
    delivery_contract = evaluate_delivery_contract(job_dir=job_dir, message=message, candidate_gate=candidate_gate, review_gate=review_gate)
    if delivery_contract.get("status") != "ready_to_send":
        reasons = ", ".join(str(reason) for reason in delivery_contract.get("reasons", []))
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="delivery_contract_rejected",
            last_error="delivery_contract_rejected: " + reasons,
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, "review_gate": review_gate, "delivery_contract": delivery_contract, **prompt_common},
            exit_code=5,
        )

    if not env.get("FEISHU_APP_ID") or not env.get("FEISHU_APP_SECRET"):
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="delivery_preflight_missing",
            last_error="delivery_preflight_missing: FEISHU_APP_ID / FEISHU_APP_SECRET are required",
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, "review_gate": review_gate, "delivery_contract": delivery_contract, **prompt_common},
            exit_code=6,
        )

    store.mark_status(task_id=str(task_id), status="uploading_to_feishu", worker_id=str(worker_id), last_error=None)
    try:
        delivery_runner = delivery_sender or send_feishu_image_from_contract
        delivery_readback = delivery_runner(
            image_path=Path(str(delivery_contract.get("image_path") or "")),
            chat_id=str(delivery_contract.get("chat_id") or ""),
            reply_to=str(delivery_contract.get("reply_to") or ""),
            candidate_sha256=str(delivery_contract.get("image_sha256") or ""),
            environ=env,
        )
    except Exception as exc:  # noqa: BLE001 - convert to terminal safe error
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="delivery_failed",
            last_error=f"delivery_failed: {exc.__class__.__name__}: {exc}",
            extra={"browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, "review_gate": review_gate, "delivery_contract": delivery_contract, **prompt_common},
            exit_code=6,
        )

    (job_dir / "delivery_readback.json").write_text(_safe_json(delivery_readback), encoding="utf-8")
    if delivery_readback.get("verified") is not True or delivery_readback.get("readback_msg_type") != "image":
        return _terminal_failure(
            store=store,
            task_id=str(task_id),
            worker_id=str(worker_id),
            job_dir=job_dir,
            reason="delivery_readback_failed",
            last_error="delivery_readback_failed: expected verified image read-back",
            extra={"delivery_readback": delivery_readback, "browser_preflight": browser_preflight, "generation_result": generation_result or {}, "candidate_gate": candidate_gate, "review_gate": review_gate, "delivery_contract": delivery_contract, **prompt_common},
            exit_code=6,
        )

    return _terminal_success(
        store=store,
        task_id=str(task_id),
        worker_id=str(worker_id),
        job_dir=job_dir,
        payload={
            "browser_preflight": browser_preflight,
            "generation_result": generation_result or {},
            "candidate_gate": candidate_gate,
            "review_gate": review_gate,
            "delivery_contract": delivery_contract,
            "delivery_readback": delivery_readback,
            **prompt_common,
        },
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_worker(
        db_path=Path(args.db),
        runtime_root=Path(args.runtime_root),
        worker_id=str(args.worker_id),
        task_id=str(args.task_id),
        environ=os.environ,
    )
    print(_safe_json(result), file=sys.stderr)
    return int(result.get("exit_code") or 0)


if __name__ == "__main__":  # pragma: no cover - CLI guard
    raise SystemExit(main())
