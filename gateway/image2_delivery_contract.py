"""Delivery contract — final gate before native Feishu image send."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping


def evaluate_delivery_contract(
    *,
    job_dir: Any,
    message: Mapping[str, Any],
    candidate_gate: Mapping[str, Any],
    review_gate: Mapping[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    """Build the delivery contract from candidate gate + message context.

    Extracts the accepted candidate's image path and SHA256 from the
    candidate gate result, and chat_id / reply_to from the Feishu message
    payload.  Returns ``ready_to_send`` only when all required fields are
    present.
    """
    accepted = candidate_gate.get("accepted") or {}

    image_path = str(accepted.get("path") or "")
    image_sha256 = str(accepted.get("sha256") or "")

    chat_id = str(message.get("chat_id") or "")
    feishu_message_id = str(message.get("feishu_message_id") or "")
    root_id = str(message.get("root_id") or "")
    thread_id = str(message.get("thread_id") or "")

    # Prefer feishu_message_id for reply-to; fall back to root_id / thread_id
    reply_to = feishu_message_id or root_id or thread_id or ""

    reasons: list[str] = []
    if not image_path:
        reasons.append("missing_image_path")
    if not Path(image_path).is_file():
        reasons.append("image_file_not_found")
    if not chat_id:
        reasons.append("missing_chat_id")
    if not image_sha256:
        reasons.append("missing_image_sha256")

    if reasons:
        return {
            "status": "rejected",
            "reasons": reasons,
            "image_path": image_path,
            "image_sha256": image_sha256,
            "chat_id": chat_id,
            "reply_to": reply_to,
        }

    return {
        "status": "ready_to_send",
        "reasons": [],
        "image_path": image_path,
        "image_sha256": image_sha256,
        "chat_id": chat_id,
        "reply_to": reply_to,
    }
