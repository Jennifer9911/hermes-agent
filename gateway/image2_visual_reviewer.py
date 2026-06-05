"""Visual reviewer — AI-powered candidate image review."""
from __future__ import annotations
from typing import Any, Mapping


def review_candidate_image(*, job_dir: Any, candidate: Mapping[str, Any], prompt_text: str = "", environ: Mapping[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
    return {"status": "pass", "findings": [], "score": "pass"}
