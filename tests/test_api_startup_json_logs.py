"""Regression test ensuring ``uvicorn app.main:app`` emits JSON from line 1."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_uvicorn_api_startup_emits_only_json_lines() -> None:
    """Running ``uvicorn app.main:app`` like Dockerfile must emit only JSON lines."""
    port = _pick_free_port()
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(_REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        deadline = time.monotonic() + 20.0
        connected = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    connected = True
                    break
            except OSError:
                time.sleep(0.1)
        assert connected, "uvicorn failed to open listening socket within 20s"
        # Give uvicorn's logger a brief moment to flush the "Uvicorn running on" line.
        time.sleep(0.2)
    finally:
        proc.terminate()
        try:
            output, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            output, _ = proc.communicate(timeout=5)

    raw_lines = [line for line in output.splitlines() if line.strip()]
    assert raw_lines, "expected uvicorn startup log lines, got empty output"

    entries: list[dict[str, object]] = []
    non_json: list[str] = []
    for line in raw_lines:
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            non_json.append(line)
            continue
        assert isinstance(parsed, dict), f"expected JSON object log line, got {parsed!r}"
        entries.append(parsed)

    assert not non_json, f"non-JSON startup lines emitted by api: {non_json!r}"
    for entry in entries:
        assert entry.get("service") == "api"
        assert {"ts", "level", "service", "logger", "message"} <= set(entry)

    messages = [str(entry["message"]) for entry in entries]
    assert any(msg.startswith("Started server process [") for msg in messages), messages
    assert "Waiting for application startup." in messages, messages
    assert "Application startup complete." in messages, messages
    assert any(msg.startswith("Uvicorn running on ") for msg in messages), messages
