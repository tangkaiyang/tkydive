"""Reproducible local benchmark: single-step vs batch over real MCP stdio.

The benchmark starts a local temporary HTTP server on 127.0.0.1 and drives the
real ``tkydive`` MCP server through the actual MCP stdio protocol
(``mcp.ClientSession`` + subprocess), using a dedicated headless Edge launched
by tkydive. No external network, normal browser profile or real desktop
screenshot/input is used: the subprocess gets a test-only ``sitecustomize``
hook that blocks optional desktop screenshot/input modules and substitutes a
synthetic image for Pillow's ``ImageGrab``.

Run from the repository root:

    .venv/Scripts/python.exe scripts/tkydive_browser_benchmark.py --rounds 20
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"

_BENCH_HTML = """<!doctype html>
<html><head><title>Benchmark</title></head><body>
<h1>Benchmark</h1>
<label for="bench-input">Benchmark Input</label>
<input id="bench-input" name="bench-input" type="text">
<button type="button" id="apply" onclick="applyValue()">Apply</button>
<div id="status">Idle</div>
<div id="scrollstate">Not scrolled</div>
<div style="height:2000px">Spacer</div>
<script>
var statusEl = document.getElementById('status');
document.getElementById('bench-input').addEventListener('input', function () {
  statusEl.textContent = 'Input changed';
});
function applyValue() {
  statusEl.textContent = 'Applied: ' + document.getElementById('bench-input').value;
}
window.addEventListener('scroll', function () {
  document.getElementById('scrollstate').textContent =
    window.scrollY > 0 ? 'Scrolled Yes' : 'Not scrolled';
});
</script>
</body></html>
"""

_SITECUSTOMIZE = """\
import sys

from PIL import Image, ImageGrab


def _fake_grab(*args, **kwargs):
    return Image.new("RGB", (64, 64), color=(0, 0, 0))


ImageGrab.grab = _fake_grab

for _module_name in ("mss", "pyautogui"):
    sys.modules[_module_name] = None
"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D102 - silence benchmark server
        return

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        data = _BENCH_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _server_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("UCC_")}
    env["UCC_HOME"] = str(tmp_path / "bench-home")
    env["UCC_LOGGING__CONSOLE"] = "false"
    env["UCC_VISION__ENABLED"] = "false"
    env["UCC_OCR__ENABLED"] = "false"
    env["UCC_TKYDIVE__EXECUTE"] = "true"
    env["UCC_TKYDIVE__FAKE_DESKTOP"] = "false"
    env["UCC_TKYDIVE__BROWSER__ENABLED"] = "true"
    env["UCC_TKYDIVE__BROWSER__HEADLESS"] = "true"
    env["UCC_TKYDIVE__BROWSER__TIMEOUT_S"] = "2"
    env["UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION"] = "true"
    env["UCC_TKYDIVE__BROWSER__BATCH_TIMEOUT_S"] = "30"
    isolation_dir = tmp_path / "bench-isolation"
    isolation_dir.mkdir(parents=True, exist_ok=True)
    (isolation_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    pythonpath = [str(isolation_dir), str(SRC)]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return env


def _steps(base_url: str, round_index: int) -> list[dict[str, Any]]:
    return [
        {"action": "open", "url": f"{base_url}/bench?round={round_index}"},
        {"action": "fill", "name": "Benchmark Input", "text": "Ada"},
        {"action": "wait_text", "text": "Input changed", "timeout_s": 2},
        {"action": "click", "name": "Apply"},
        {"action": "wait_text", "text": "Applied: Ada", "timeout_s": 2},
        {"action": "scroll", "dy": 600},
        {"action": "wait_text", "text": "Scrolled Yes", "timeout_s": 2},
        {"action": "inspect"},
    ]


def _payload(result: Any) -> dict:
    content = getattr(result, "content", result)
    for item in content or []:
        text = getattr(item, "text", None)
        if text:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    return {"ok": False, "error": {"type": "EmptyResult", "message": "empty MCP payload"}}


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


async def _call_browser(session: ClientSession, arguments: dict) -> dict:
    return _payload(await session.call_tool("tkydive.browser", arguments))


async def _run_mode(
    tmp_path: Path, base_url: str, *, mode: str, rounds: int
) -> dict[str, Any]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tkydive"],
        env=_server_env(tmp_path / f"bench-{mode}"),
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init_started = time.perf_counter()
            await session.initialize()
            session_init_ms = (time.perf_counter() - init_started) * 1000.0

            cold_started = time.perf_counter()
            cold = await _call_browser(
                session, {"action": "open", "url": f"{base_url}/bench"}
            )
            cold_start_ms = (time.perf_counter() - cold_started) * 1000.0
            if not cold.get("ok"):
                raise RuntimeError(
                    f"cold open failed: {cold.get('error', {}).get('type', 'unknown')}"
                )

            async def one_round(round_index: int) -> tuple[bool, int, float | None]:
                steps = _steps(base_url, round_index)
                calls = 0
                if mode == "single":
                    for step in steps:
                        calls += 1
                        result = await _call_browser(session, step)
                        if not result.get("ok"):
                            return False, calls, None
                    return True, calls, None
                calls = 1
                result = await _call_browser(
                    session, {"action": "batch", "steps": steps}
                )
                ok = (
                    result.get("ok") is True
                    and result.get("completed_steps") == len(steps)
                    and result.get("failed_step") is None
                )
                server_total = result.get("total_elapsed_ms")
                return (
                    ok,
                    calls,
                    float(server_total) if isinstance(server_total, int) else None,
                )

            warmup_started = time.perf_counter()
            warmup_ok, _, _ = await one_round(999999)
            warmup_ms = (time.perf_counter() - warmup_started) * 1000.0
            if not warmup_ok:
                raise RuntimeError(f"warmup round failed for mode={mode}")

            times_ms: list[float] = []
            server_times_ms: list[float] = []
            successes = 0
            total_calls = 0
            for round_index in range(rounds):
                started = time.perf_counter()
                ok, calls, server_total = await one_round(round_index)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                total_calls += calls
                if ok:
                    successes += 1
                times_ms.append(elapsed_ms)
                if server_total is not None:
                    server_times_ms.append(server_total)

    return {
        "mode": mode,
        "mcp_calls_per_round": len(_steps(base_url, 0)) if mode == "single" else 1,
        "total_mcp_calls_measured": total_calls,
        "success_rate": successes / rounds if rounds else 0.0,
        "successes": successes,
        "rounds": rounds,
        "session_init_ms": round(session_init_ms, 3),
        "cold_browser_start_ms": round(cold_start_ms, 3),
        "warmup_round_ms": round(warmup_ms, 3),
        "warm_p50_ms": round(_percentile(times_ms, 0.50), 3),
        "warm_p95_ms": round(_percentile(times_ms, 0.95), 3),
        "warm_mean_ms": round(statistics.fmean(times_ms), 3) if times_ms else 0.0,
        "warm_min_ms": round(min(times_ms), 3) if times_ms else 0.0,
        "warm_max_ms": round(max(times_ms), 3) if times_ms else 0.0,
        "round_times_ms": [round(value, 3) for value in times_ms],
        "server_total_elapsed_ms_p50": (
            round(_percentile(server_times_ms, 0.50), 3) if server_times_ms else None
        ),
        "server_total_elapsed_ms_p95": (
            round(_percentile(server_times_ms, 0.95), 3) if server_times_ms else None
        ),
    }


def _version(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "unknown"


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    try:
        with tempfile.TemporaryDirectory(prefix="tkydive-browser-bench-") as tmp:
            tmp_path = Path(tmp)
            single = await _run_mode(
                tmp_path, base_url, mode="single", rounds=args.rounds
            )
            batch = await _run_mode(
                tmp_path, base_url, mode="batch", rounds=args.rounds
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    p50_ratio = (
        batch["warm_p50_ms"] / single["warm_p50_ms"]
        if single["warm_p50_ms"] > 0
        else None
    )
    return {
        "protocol": "mcp-stdio (actual MCP protocol via mcp.ClientSession subprocess; not in-process)",
        "headless": True,
        "browser_channel": "msedge",
        "local_server": base_url + "/bench",
        "rounds": args.rounds,
        "actions_per_round": len(_steps(base_url, 0)),
        "action_sequence": [step["action"] for step in _steps(base_url, 0)],
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "playwright": _version("playwright"),
            "mcp": _version("mcp"),
        },
        "results": {"single": single, "batch": batch},
        "comparison": {
            "mcp_calls_single": single["mcp_calls_per_round"],
            "mcp_calls_batch": batch["mcp_calls_per_round"],
            "mcp_call_reduction": (
                f"{single['mcp_calls_per_round']} -> {batch['mcp_calls_per_round']}"
            ),
            "batch_vs_single_p50_ratio": (
                round(p50_ratio, 3) if p50_ratio is not None else None
            ),
            "batch_speedup_p50": (
                round(1.0 / p50_ratio, 3) if p50_ratio else None
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local single-step vs batch browser benchmark (real MCP stdio + headless Edge)"
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=20,
        help="measured warm rounds per mode (minimum 20; default 20)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="optional path to write the JSON summary",
    )
    args = parser.parse_args(argv)
    if args.rounds < 20:
        parser.error("--rounds must be at least 20")
    summary = asyncio.run(_run(args))
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    both_ok = (
        summary["results"]["single"]["success_rate"] == 1.0
        and summary["results"]["batch"]["success_rate"] == 1.0
    )
    return 0 if both_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
