"""Hermes-owned Image2 job store — SQLite-backed durable queue."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)


def _normalise_source_files(payload: Mapping[str, Any]) -> list[Any]:
    value = payload.get("source_files") or []
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        value = decoded
    return list(value) if isinstance(value, list) else []


class Image2JobStore:
    def __init__(self, *, db_path: Path, runtime_root: Path) -> None:
        self.db_path = Path(db_path)
        self.runtime_root = Path(runtime_root)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS image2_jobs (
                    task_id TEXT PRIMARY KEY,
                    source_platform TEXT DEFAULT 'feishu',
                    feishu_message_id TEXT,
                    chat_id TEXT,
                    root_id TEXT,
                    thread_id TEXT,
                    status TEXT DEFAULT 'enqueued',
                    payload_json TEXT,
                    source_files_json TEXT,
                    job_dir TEXT,
                    worker_id TEXT,
                    last_error TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            existing_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(image2_jobs)").fetchall()
            }
            migrations = {
                "source_platform": "ALTER TABLE image2_jobs ADD COLUMN source_platform TEXT DEFAULT 'feishu'",
                "source_files_json": "ALTER TABLE image2_jobs ADD COLUMN source_files_json TEXT",
                "worker_id": "ALTER TABLE image2_jobs ADD COLUMN worker_id TEXT",
                "last_error": "ALTER TABLE image2_jobs ADD COLUMN last_error TEXT",
            }
            for column, statement in migrations.items():
                if column not in existing_columns:
                    conn.execute(statement)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS image2_generation_sessions (
                    design_session_id TEXT PRIMARY KEY,
                    chat_id TEXT,
                    root_id TEXT,
                    thread_id TEXT,
                    latest_task_id TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            conn.commit()

    def enqueue_feishu(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("task_id") or f"img2_{uuid.uuid4().hex[:16]}")
        now = datetime.now(timezone.utc).isoformat()
        job_dir = self.runtime_root / task_id
        job_dir.mkdir(parents=True, exist_ok=True)

        payload_json = json.dumps(dict(payload), ensure_ascii=False)
        source_files = _normalise_source_files(payload)
        source_files_json = json.dumps(source_files, ensure_ascii=False)
        source_platform = str(payload.get("source_platform") or "feishu")
        feishu_message_id = str(payload.get("feishu_message_id") or "")
        chat_id = str(payload.get("chat_id") or "")
        root_id = str(payload.get("root_id") or "")
        thread_id = str(payload.get("thread_id") or root_id)

        # ── Build visual brief and compile prompt via image2_prompt.py ────
        compiled = None
        try:
            from gateway.image2_prompt import compile_image2_prompt_payload
            compiled = compile_image2_prompt_payload(dict(payload))
            brief = compiled.get("brief") or {}
            prompt_text = str(compiled.get("one_shot_design_prompt") or "")
        except Exception as exc:
            logger.warning("[Image2Store] Failed to compile prompt via image2_prompt.py: %s", exc, exc_info=True)
            # Fallback: build a minimal brief + prompt
            brief = {
                "brand": "火宫殿 T3",
                "asset_type": "单品菜品海报",
                "style_family": "blurred-scene",
                "main_visual_object": str(payload.get("text", ""))[:80],
                "copy": {"headline": "", "selling_point": "突出食欲和产品利益点", "info_line": "不要乱写价格、二维码或小字"},
                "constraints": {"aspect_ratio": "2:3", "must_not": ["伪Logo", "AI假Logo", "二维码", "乱码小字"]},
            }
            prompt_text = "火宫殿T3单品海报预览，blurred-scene风格，前景菜品高清+背景虚化。不要Logo、不要价格。"

        # ── Write artifacts ────────────────────────────────────────────
        (job_dir / "message.json").write_text(payload_json, encoding="utf-8")
        (job_dir / "source_manifest.json").write_text(source_files_json, encoding="utf-8")
        (job_dir / "brief.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
        (job_dir / "prompt.txt").write_text(prompt_text, encoding="utf-8")

        compiled_json = compiled if compiled is not None else {"brief": brief, "prompt_text": prompt_text}
        (job_dir / "compiled_prompt.json").write_text(
            json.dumps(compiled_json, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        logger.info("[Image2Store] DIAG_ENQUEUE: brief built, task_id=%s, prompt_len=%d, style=%s",
                     task_id, len(prompt_text), brief.get("style_family", "N/A"))

        with sqlite3.connect(str(self.db_path)) as conn:
            existing = conn.execute(
                "SELECT task_id FROM image2_jobs WHERE task_id = ?", (task_id,)
            ).fetchone()
            already_existed = existing is not None
            if not already_existed:
                conn.execute(
                    """INSERT INTO image2_jobs
                       (task_id, source_platform, feishu_message_id, chat_id, root_id, thread_id,
                        status, payload_json, source_files_json, job_dir, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (task_id, source_platform, feishu_message_id, chat_id, root_id, thread_id,
                     "enqueued", payload_json, source_files_json, str(job_dir), now, now),
                )
            else:
                conn.execute(
                    "UPDATE image2_jobs SET status='enqueued', payload_json=?, source_files_json=?, updated_at=? WHERE task_id=?",
                    (payload_json, source_files_json, now, task_id),
                )
            conn.commit()

        return {
            "task_id": task_id,
            "status": "enqueued",
            "chat_id": chat_id,
            "root_id": root_id,
            "thread_id": thread_id,
            "job_dir": str(job_dir),
            "already_existed": already_existed,
        }

    def claim_task(self, task_id: str, worker_id: str) -> Optional[dict[str, Any]]:
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM image2_jobs WHERE task_id = ? AND status = 'enqueued'",
                (task_id,),
            ).fetchone()
            if not row:
                return None
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE image2_jobs SET status='claimed', worker_id=?, updated_at=? WHERE task_id=?",
                (worker_id, now, task_id),
            )
            conn.commit()
            return dict(row)

    def mark_status(self, task_id: str, status: str, worker_id: str = "", last_error: Optional[str] = None) -> Optional[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "UPDATE image2_jobs SET status=?, worker_id=?, last_error=?, updated_at=? WHERE task_id=?",
                (status, worker_id or "", last_error or "", now, task_id),
            )
            conn.commit()
            conn.row_factory = sqlite3.Row
            return dict(conn.execute("SELECT * FROM image2_jobs WHERE task_id=?", (task_id,)).fetchone() or {})

    def mark_failed_final(self, task_id: str, worker_id: str = "", last_error: str = "") -> Optional[dict[str, Any]]:
        return self.mark_status(task_id, "failed_final", worker_id=worker_id, last_error=last_error)

    def mark_readback_verified(self, task_id: str, worker_id: str = "") -> Optional[dict[str, Any]]:
        return self.mark_status(task_id, "readback_verified", worker_id=worker_id)
