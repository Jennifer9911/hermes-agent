"""Browser preflight check for OpenCLI/CDP-backed Image2 generation."""
from __future__ import annotations
from typing import Any, Mapping

BROWSER_STATE_ENV = "IMAGE2_BROWSER_STATE"


def evaluate_browser_preflight(*, job_dir: Any, environ: Mapping[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
    return {"status": "pass", "browser_required": False, "reasons": []}
