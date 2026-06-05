#!/usr/bin/env python3
"""Playwright ChatGPT Image Generator — CDP-driven, visible browser.

Connects to an existing Chrome browser via CDP (default: localhost:9222),
navigates to chatgpt.com, sends an image generation prompt, waits for
completion, and downloads the resulting images.

Usage:
  python playwright_chatgpt_cli.py --prompt "text" --output ./candidates
  python playwright_chatgpt_cli.py --prompt-file prompt.txt --output ./candidates --timeout 300
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _page_image_urls(page: Any) -> set[str]:
    try:
        urls = await page.evaluate("""() => {
            const imgs = document.querySelectorAll([
                'img[src*="/backend-api/estuary/content"]',
                'img[src*="oaidalleapiprodscus"]',
                'img[src*="oaiusercontent"]',
                'img[src*="sdmntpr"]'
            ].join(','));
            return Array.from(imgs).map(img => img.currentSrc || img.src).filter(Boolean);
        }""")
    except Exception:
        return set()
    return {str(url) for url in urls or [] if str(url).startswith("http")}


async def _wait_for_new_page_image_urls(page: Any, before_urls: set[str], *, timeout: int = 15) -> set[str]:
    deadline = time.monotonic() + timeout
    latest: set[str] = set()
    while time.monotonic() < deadline:
        current = await _page_image_urls(page)
        latest = current - set(before_urls)
        if latest:
            return latest
        await asyncio.sleep(1)
    return latest


async def _wait_for_image_results(
    page: Any,
    timeout: int,
    *,
    ignore_urls: set[str] | None = None,
    ignore_name_stems: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Poll for generated images on the ChatGPT page, download them."""
    results: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    seen_urls: set[str] = set(ignore_urls or set())

    while time.monotonic() < deadline:
        # Try to find generated images in the conversation
        try:
            # ChatGPT places generated images in <img> elements within the
            # assistant's response.  The current UI serves them through
            # /backend-api/estuary/content; older sessions used oaidalle CDN.
            images = await page.evaluate("""() => {
                const imgs = document.querySelectorAll([
                    'img[src*="/backend-api/estuary/content"]',
                    'img[src*="oaidalleapiprodscus"]',
                    'img[src*="oaiusercontent"]',
                    'img[src*="sdmntpr"]'
                ].join(','));
                return Array.from(imgs).map(img => ({
                    src: img.currentSrc || img.src,
                    alt: img.alt || '',
                    width: img.naturalWidth,
                    height: img.naturalHeight
                })).filter(img => img.src && img.width >= 256 && img.height >= 256);
            }""")

            for img in images:
                url = img.get("src", "")
                alt = str(img.get("alt", "") or "")
                if ignore_name_stems and any(stem and (stem in alt or stem in url) for stem in ignore_name_stems):
                    continue
                if url and url not in seen_urls and url.startswith("http"):
                    seen_urls.add(url)
                    results.append({
                        "url": url,
                        "alt": alt,
                        "width": img.get("width", 0),
                        "height": img.get("height", 0),
                        "found_at": _utc_now(),
                    })
        except Exception:
            pass

        # Also check for error/blocked indicators
        try:
            blocked = await page.evaluate("""() => {
                const body = document.body?.innerText || '';
                return body.includes('content policy') || body.includes('unable to generate');
            }""")
            if blocked:
                return [{"error": "blocked_by_content_policy", "found_at": _utc_now()}]
        except Exception:
            pass

        if results:
            break

        await asyncio.sleep(3)

    return results


async def _send_image_prompt(
    page: Any,
    prompt_text: str,
    timeout: int,
    *,
    ignore_urls: set[str] | None = None,
    ignore_name_stems: set[str] | None = None,
) -> dict[str, Any]:
    """Send an image generation prompt via ChatGPT UI and wait for results."""
    started_at = _utc_now()

    # Wait for ChatGPT to be ready. The current UI can expose hidden fallback
    # textareas before the visible composer, so choose a visible editable node
    # instead of trusting the first selector match.
    selector = 'div[contenteditable], textarea, #prompt-textarea'
    await page.wait_for_function(
        """(selector) => Array.from(document.querySelectorAll(selector)).some((el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 &&
                style.visibility !== 'hidden' &&
                style.display !== 'none' &&
                !el.disabled &&
                !el.readOnly;
        })""",
        arg=selector,
        timeout=30000,
    )

    input_el = None
    for candidate in await page.query_selector_all(selector):
        try:
            if await candidate.is_visible() and await candidate.is_editable():
                input_el = candidate
                break
        except Exception:
            continue
    if not input_el:
        return {"status": "failed", "reason": "no_input_found", "started_at": started_at}

    await input_el.click()
    await asyncio.sleep(0.5)
    tag_name = (await input_el.evaluate("(el) => el.tagName.toLowerCase()")).lower()
    if tag_name == "textarea":
        await input_el.fill(prompt_text)
    else:
        await input_el.evaluate(
            """(el, value) => {
                el.focus();
                el.textContent = value;
                el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: value}));
            }""",
            prompt_text,
        )
    await asyncio.sleep(0.5)

    # Click send button
    send_btn = None
    for selector in (
        'button[data-testid="send-button"]',
        'button[aria-label="Send prompt"]',
        'button[aria-label="发送提示"]',
        'button[aria-label="发送"]',
    ):
        candidate = await page.query_selector(selector)
        if candidate:
            try:
                if await candidate.is_visible() and await candidate.is_enabled():
                    send_btn = candidate
                    break
            except Exception:
                continue
    if not send_btn:
        # Try pressing Enter
        await input_el.press("Enter")
    else:
        await send_btn.click()

    # Wait for generation to start and complete
    results = await _wait_for_image_results(page, timeout, ignore_urls=ignore_urls, ignore_name_stems=ignore_name_stems)
    completed_at = _utc_now()

    if not results:
        return {"status": "failed", "reason": "no_images_found", "started_at": started_at, "completed_at": completed_at}
    if results and "error" in results[0]:
        return {"status": "failed", "reason": results[0]["error"], "started_at": started_at, "completed_at": completed_at}

    return {
        "status": "ok",
        "images": results,
        "started_at": started_at,
        "completed_at": completed_at,
    }


async def _upload_source_files(page: Any, files: list[str]) -> dict[str, Any]:
    """Attach source images to the ChatGPT composer when present."""
    existing = [str(Path(item).expanduser()) for item in files if Path(item).expanduser().is_file()]
    if not existing:
        return {"status": "skipped", "files": []}
    before_urls = await _page_image_urls(page)

    try:
        await page.wait_for_function(
            """() => document.querySelectorAll('input[type="file"], div[contenteditable], textarea, #prompt-textarea').length > 0""",
            timeout=45000,
        )
    except Exception:
        return {"status": "failed", "reason": "composer_not_ready_for_upload", "files": existing}

    file_inputs = await page.query_selector_all('input[type="file"]')
    for file_input in file_inputs:
        try:
            await file_input.set_input_files(existing)
            upload_urls = await _wait_for_new_page_image_urls(page, before_urls, timeout=15)
            return {"status": "uploaded", "files": existing, "image_urls": sorted(upload_urls)}
        except Exception:
            continue

    for selector in (
        'button[aria-label*="添加"]',
        'button[aria-label*="上传"]',
        'button[aria-label*="Attach"]',
        'button[aria-label*="Upload"]',
        'button[data-testid*="attach"]',
    ):
        button = await page.query_selector(selector)
        if not button:
            continue
        try:
            async with page.expect_file_chooser(timeout=3000) as chooser_info:
                await button.click()
            chooser = await chooser_info.value
            await chooser.set_files(existing)
            upload_urls = await _wait_for_new_page_image_urls(page, before_urls, timeout=15)
            return {"status": "uploaded", "files": existing, "image_urls": sorted(upload_urls)}
        except Exception:
            continue

    return {"status": "failed", "reason": "no_file_input_found", "files": existing}


async def _download_images(
    page: Any,
    images: list[dict[str, Any]],
    output_dir: Path,
) -> list[dict[str, Any]]:
    """Download generated images via the page context to preserve auth cookies."""
    downloaded: list[dict[str, Any]] = []
    output_dir.mkdir(parents=True, exist_ok=True)

    for i, img in enumerate(images):
        url = img.get("url", "")
        if not url:
            continue

        # Use fetch via page context to get proper auth
        try:
            response = await page.evaluate("""async (url) => {
                const resp = await fetch(url);
                if (!resp.ok) return null;
                const blob = await resp.blob();
                const reader = new FileReader();
                return new Promise((resolve) => {
                    reader.onloadend = () => resolve({
                        ok: true,
                        dataUrl: reader.result,
                        contentType: resp.headers.get('content-type') || 'image/png'
                    });
                    reader.readAsDataURL(blob);
                });
            }""", url)

            if not response or not response.get("ok"):
                continue

            # Decode base64 data URL
            data_url = response["dataUrl"]
            import base64
            header, encoded = data_url.split(",", 1)
            data = base64.b64decode(encoded)

            # Determine extension
            ext = ".png"
            if "jpeg" in response.get("contentType", ""):
                ext = ".jpg"
            elif "webp" in response.get("contentType", ""):
                ext = ".webp"

            filename = f"chatgpt_{int(time.time() * 1000)}_{i}{ext}"
            filepath = output_dir / filename
            filepath.write_bytes(data)

            downloaded.append({
                "path": str(filepath),
                "url": url,
                "sha256": _sha256_file(filepath),
                "size": len(data),
                "width": img.get("width", 0),
                "height": img.get("height", 0),
            })
        except Exception as exc:
            downloaded.append({"url": url, "error": str(exc)})

    return downloaded


async def run_playwright_generation(
    *,
    prompt_text: str,
    output_dir: Path,
    cdp_url: str = "http://localhost:9222",
    timeout: int = 300,
    source_files: list[str] | None = None,
) -> dict[str, Any]:
    """Main entry point: connect via CDP, generate, download."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "status": "failed",
            "reason": "playwright_not_installed",
            "hint": "pip install playwright && playwright install chromium",
            "prompt_text": prompt_text,
        }

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()

        # Navigate to ChatGPT
        await page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2)

        # Check we're logged in
        current_url = page.url
        if "auth" in current_url or "login" in current_url:
            return {
                "status": "failed",
                "reason": "not_logged_in",
                "current_url": current_url,
                "hint": "Log into chatgpt.com in the browser at localhost:9222 first",
            }

        upload_result = await _upload_source_files(page, list(source_files or []))
        if upload_result.get("status") == "failed":
            return {"status": "failed", "reason": "source_upload_failed", "source_upload": upload_result}
        baseline_image_urls = await _page_image_urls(page)
        baseline_image_urls.update(str(url) for url in upload_result.get("image_urls") or [])
        source_name_stems = {Path(path).stem for path in list(source_files or []) if str(path).strip()}

        result = await _send_image_prompt(
            page,
            prompt_text,
            timeout,
            ignore_urls=baseline_image_urls,
            ignore_name_stems=source_name_stems,
        )
        if result.get("status") != "ok":
            return {**result, "source_upload": upload_result}

        images = result.get("images", [])
        if not images:
            return {"status": "failed", "reason": "no_images_in_result", **result}

        downloaded = await _download_images(page, images, output_dir)
        await page.close()

        return {
            "status": "pass",
            "images": images,
            "downloaded": downloaded,
            "source_upload": upload_result,
            "started_at": result.get("started_at"),
            "completed_at": _utc_now(),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Playwright CDP ChatGPT Image Generator")
    parser.add_argument("--prompt", help="Image generation prompt text")
    parser.add_argument("--prompt-file", help="Read prompt from file")
    parser.add_argument("--output", required=True, help="Output directory for images")
    parser.add_argument("--cdp-url", default="http://localhost:9222", help="Chrome CDP URL")
    parser.add_argument("--timeout", type=int, default=300, help="Max wait seconds for generation")
    parser.add_argument("--file", action="append", default=[], help="Source image file to attach before prompting")
    parser.add_argument("--json", action="store_true", help="Output result as JSON")
    args = parser.parse_args()

    prompt_text = args.prompt or ""
    if args.prompt_file:
        prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")

    if not prompt_text.strip():
        print("Error: --prompt or --prompt-file required", file=sys.stderr)
        sys.exit(1)

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    result = asyncio.run(run_playwright_generation(
        prompt_text=prompt_text,
        output_dir=output_dir,
        cdp_url=args.cdp_url,
        timeout=args.timeout,
        source_files=args.file,
    ))

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("status") == "pass":
        downloaded = result.get("downloaded", [])
        for d in downloaded:
            print(f"OK: {d.get('path')} ({d.get('size', 0)} bytes, sha256={d.get('sha256', '')[:16]}...)")
    else:
        print(f"FAIL: {result.get('reason')}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
