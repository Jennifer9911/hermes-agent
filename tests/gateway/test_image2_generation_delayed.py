from __future__ import annotations

import json
from pathlib import Path

from gateway.image2_generation import run_opencli_generation, _sha256_file


class DummyProc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_run_opencli_generation_uses_delayed_download_when_immediate_attempt_is_blocked(monkeypatch, tmp_path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"source-bytes")
    delayed_png = tmp_path / "candidates_delayed" / "chatgpt_delayed.png"

    calls: list[list[str]] = []

    def fake_run(cmd, cwd=None, env=None, text=None, capture_output=None, timeout=None):
        calls.append(list(cmd))
        if cmd[:3] == ["opencli", "chatgpt", "image"]:
            return DummyProc(
                0,
                stdout=json.dumps([
                    {
                        "status": "⚠️ blocked",
                        "file": "📁 -",
                        "link": "🔗 https://chatgpt.com/c/test-delayed",
                    }
                ]),
            )
        if cmd[:3] == ["opencli", "chatgpt", "image-download"]:
            delayed_png.parent.mkdir(parents=True, exist_ok=True)
            delayed_png.write_bytes(b"fresh-generated-image")
            return DummyProc(
                0,
                stdout=json.dumps([
                    {
                        "status": "✅ saved",
                        "file": f"📁 {delayed_png}",
                        "link": "🔗 https://chatgpt.com/c/test-delayed",
                    }
                ]),
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("gateway.image2_generation.subprocess.run", fake_run)
    monkeypatch.setattr("gateway.image2_generation.time.sleep", lambda _seconds: None)

    result = run_opencli_generation(
        job_dir=tmp_path,
        prompt_text="把这个菜抠出来，单独换个背景",
        environ={
            "PATH": "/Users/test/.local/bin:/usr/bin:/bin",
            "IMAGE2_DELAYED_DOWNLOAD_SLEEP_SECONDS": "0",
        },
        source_files=[{"path": str(source)}],
    )

    assert result["status"] == "saved_delayed"
    assert result["files"] == [str(delayed_png)]
    assert _sha256_file(result["files"][0]) != _sha256_file(source)
    assert calls[0][:3] == ["opencli", "chatgpt", "image"]
    assert any(call[:3] == ["opencli", "chatgpt", "image-download"] for call in calls)
    generation = json.loads((tmp_path / "generation_result.json").read_text(encoding="utf-8"))
    assert generation["status"] == "saved_delayed"
    assert generation["attempts"][-1]["attempt"] == "delayed_download"
