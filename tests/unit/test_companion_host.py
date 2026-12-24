"""Unit tests for native host fail-closed startup and framing checks."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from tkydive.companion_protocol import MAX_FRAME_BYTES, PROTOCOL_VERSION, encode_frame

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC = PROJECT_ROOT / "src"
EXT_ID = "a" * 32
OTHER_ID = "b" * 32


def _host_env(tmp_path: Path, *, config: Path | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("TKYDIVE_COMPANION_")}
    env["TKYDIVE_COMPANION_RUNTIME_DIR"] = str(tmp_path / "runtime")
    if config is not None:
        env["TKYDIVE_COMPANION_CONFIG"] = str(config)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _config(tmp_path: Path, ids: list[str] | None = None) -> Path:
    path = tmp_path / "host.json"
    path.write_text(
        json.dumps({"v": PROTOCOL_VERSION, "allowed_extension_ids": ids or [EXT_ID]}),
        encoding="utf-8",
    )
    return path


def _run_host(
    tmp_path: Path,
    *,
    origin: str | None,
    payload: bytes = b"",
    config: Path | None = None,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess:
    args = [sys.executable, "-m", "tkydive.companion_host"]
    if origin is not None:
        args.append(origin)
    return subprocess.run(
        args,
        input=payload,
        capture_output=True,
        cwd=str(PROJECT_ROOT),
        env=_host_env(tmp_path, config=config),
        timeout=timeout,
        check=False,
    )


class TestNativeHostFailClosed:
    def test_missing_or_invalid_origin(self, tmp_path):
        for origin in (None, "", "not-an-origin", f"chrome-extension://{EXT_ID}", f"https://{EXT_ID}/"):
            proc = _run_host(tmp_path, origin=origin, config=_config(tmp_path))
            assert proc.returncode == 2
            assert proc.stdout == b""
            assert b"tkydive companion host" in proc.stderr

    def test_extension_not_in_allowlist(self, tmp_path):
        proc = _run_host(
            tmp_path,
            origin=f"chrome-extension://{EXT_ID}/",
            config=_config(tmp_path, [OTHER_ID]),
        )
        assert proc.returncode == 2
        assert proc.stdout == b""

    def test_missing_or_invalid_config(self, tmp_path):
        proc = _run_host(
            tmp_path,
            origin=f"chrome-extension://{EXT_ID}/",
            config=tmp_path / "missing.json",
        )
        assert proc.returncode == 2
        assert proc.stdout == b""
        bad = tmp_path / "bad.json"
        bad.write_text('{"v":1,"allowed_extension_ids":["bad"]}', encoding="utf-8")
        proc = _run_host(tmp_path, origin=f"chrome-extension://{EXT_ID}/", config=bad)
        assert proc.returncode == 2
        assert proc.stdout == b""

    def test_bad_hello_rejected_before_ipc(self, tmp_path):
        hello = encode_frame({"v": PROTOCOL_VERSION, "type": "hello", "extensionId": OTHER_ID})
        proc = _run_host(
            tmp_path,
            origin=f"chrome-extension://{EXT_ID}/",
            payload=hello,
            config=_config(tmp_path),
        )
        assert proc.returncode == 2
        assert proc.stdout == b""

    def test_valid_hello_without_mcp_service_fails_closed(self, tmp_path):
        hello = encode_frame({"v": PROTOCOL_VERSION, "type": "hello", "extensionId": EXT_ID})
        proc = _run_host(
            tmp_path,
            origin=f"chrome-extension://{EXT_ID}/",
            payload=hello,
            config=_config(tmp_path),
        )
        assert proc.returncode == 2
        assert proc.stdout == b""
        assert b"IPC unavailable" in proc.stderr

    @pytest.mark.parametrize(
        "payload",
        [
            struct.pack("=I", MAX_FRAME_BYTES + 1),
            struct.pack("=I", 0),
            b"\x01\x00",
            struct.pack("=I", 7) + b"notjson",
        ],
    )
    def test_malformed_frames_rejected_without_stdout(self, tmp_path, payload):
        proc = _run_host(
            tmp_path,
            origin=f"chrome-extension://{EXT_ID}/",
            payload=payload,
            config=_config(tmp_path),
        )
        assert proc.returncode == 2
        assert proc.stdout == b""
