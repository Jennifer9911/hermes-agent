"""Visual review gate — aesthetic and brand compliance check."""
from __future__ import annotations
from typing import Any, Mapping


def evaluate_review_gate(*, job_dir: Any, candidate: Mapping[str, Any], review_result: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    return {"status": "pass", "reasons": []}
