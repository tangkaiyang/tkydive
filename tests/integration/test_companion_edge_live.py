"""Live integration test: isolated headless Edge, side-loaded extension, real DOM.

Playwright launches Microsoft Edge with ``launch_persistent_context`` against a
fresh temporary user-data directory (never the daily browser profile), with
``channel="msedge"``, ``headless=True`` and the current ``extension/`` directory
passed through ``--disable-extensions-except`` / ``--load-extension``.

Only a local 127.0.0.1 HTTP server is used. The test never clicks the extension
icon, grants ``activeTab``, installs anything, touches the registry, or visits
an external host. If Edge refuses to load the extension, the service-worker
checks are explicitly skipped while the real ``extension/dom.js`` functions are
still executed against a real local page.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXTENSION_DIR = PROJECT_ROOT / "extension"
MANIFEST_PATH = EXTENSION_DIR / "manifest.json"
DOM_JS_PATH = EXTENSION_DIR / "dom.js"

pytestmark = pytest.mark.timeout(120)

_HOME_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Home</title>
<style>
  html, body { margin: 0; padding: 0; }
  #spacer { height: 2600px; }
</style>
</head>
<body>
  <h1>Home</h1>
  <a href="/page2?secret=1#frag">Page Two</a>
  <a href="/hidden" style="display:none">Page Two</a>
  <a href="/hidden" style="display:none">Hidden</a>
  <a href="__CROSS_ORIGIN__/other">External</a>
  <a href="/file" download>Download</a>
  <a href="javascript:alert(1)">JS</a>
  <a href="__SAME_ORIGIN__/page2" target="_blank">Blank</a>
  <a href="http://user:pw-link-secret@127.0.0.1:__SAME_PORT__/page2">Creds</a>
  <button type="button">Submit</button>
  <button type="button" style="display:none">Hidden Button</button>
  <label>Password <input type="password" value="pw-super-secret-123"></label>
  <p>Visible text: Welcome to page two</p>
  <div id="spacer"></div>
</body>
</html>
"""

_PAGE2_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Page Two</title></head>
<body><h1>Page Two</h1><a href="/">Back Home</a></body></html>
"""

_OTHER_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Other Origin</title></head>
<body><h1>Other Origin</h1></body></html>
"""


@dataclass
class EdgeLiveSession:
    page: Any
    base_url: str
    cross_url: str
    browser_version: str | None
    browser_product: str | None
    extension_launch_error: str | None
    service_worker: Any | None
    page_errors: list[str] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)


def _playwright_api() -> tuple[Any, Any]:
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    return sync_api.sync_playwright, sync_api.Error


def _make_handler(dom_bytes: bytes, origins: dict[str, str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(
            self,
            status: int,
            body: str | bytes,
            content_type: str = "text/html; charset=utf-8",
        ) -> None:
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            path = urlsplit(self.path).path
            if path == "/":
                host, port = self.server.server_address[:2]
                same_origin = f"http://{host}:{port}"
                home = (
                    _HOME_TEMPLATE.replace("__SAME_ORIGIN__", same_origin)
                    .replace("__CROSS_ORIGIN__", origins.get("cross", "http://127.0.0.1:9"))
                    .replace("__SAME_PORT__", str(port))
                )
                self._send(200, home)
            elif path == "/page2":
                self._send(200, _PAGE2_HTML)
            elif path == "/other":
                self._send(200, _OTHER_HTML)
            elif path == "/dom.js":
                self._send(200, dom_bytes, "text/javascript; charset=utf-8")
            elif path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send(404, "<!doctype html><title>Not Found</title>")

    return Handler


def _start_server(
    handler: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, f"http://{host}:{port}"


def _wait_for_extension_worker(context: Any, timeout_s: float = 6.0) -> Any | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for worker in context.service_workers:
            url = worker.url
            if not (url.startswith("chrome-extension://") and url.endswith("/background.js")):
                continue
            try:
                manifest = worker.evaluate("chrome.runtime.getManifest()")
            except Exception:
                continue
            if manifest.get("name") == "tkydive Companion":
                return worker
        time.sleep(0.1)
    return None


def _browser_product(context: Any, page: Any) -> str | None:
    try:
        cdp = context.new_cdp_session(page)
        try:
            return cdp.send("Browser.getVersion").get("product")
        finally:
            cdp.detach()
    except Exception:
        return None


@pytest.fixture(scope="module")
def edge_live() -> Iterator[EdgeLiveSession]:
    sync_playwright, playwright_error = _playwright_api()
    dom_bytes = DOM_JS_PATH.read_bytes()
    origins: dict[str, str] = {}
    servers: list[tuple[ThreadingHTTPServer, threading.Thread, str]] = []
    profile_dirs: list[str] = []
    page_errors: list[str] = []
    console_errors: list[str] = []
    extension_launch_error: str | None = None
    context = None

    with sync_playwright() as pw:
        try:
            handler = _make_handler(dom_bytes, origins)
            primary = _start_server(handler)
            servers.append(primary)
            cross = _start_server(handler)
            servers.append(cross)
            base_url = primary[2]
            cross_url = cross[2]
            origins["cross"] = cross_url

            def launch(with_extension: bool) -> Any:
                profile_dir = tempfile.mkdtemp(prefix="tkydive-edge-live-")
                profile_dirs.append(profile_dir)
                args = [
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--disable-default-apps",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ]
                if with_extension:
                    args = [
                        f"--disable-extensions-except={EXTENSION_DIR}",
                        f"--load-extension={EXTENSION_DIR}",
                        *args,
                    ]
                return pw.chromium.launch_persistent_context(
                    profile_dir,
                    channel="msedge",
                    headless=True,
                    viewport={"width": 800, "height": 600},
                    args=args,
                )

            try:
                context = launch(with_extension=True)
            except playwright_error as exc:
                extension_launch_error = f"{type(exc).__name__}: {exc}"
                try:
                    context = launch(with_extension=False)
                except playwright_error as fallback_exc:
                    message = str(fallback_exc)
                    if any(
                        token in message
                        for token in ("Executable doesn't exist", "is not found", "No such file")
                    ):
                        pytest.skip(f"Microsoft Edge is unavailable: {fallback_exc}")
                    raise

            page = context.pages[0] if context.pages else context.new_page()
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            service_worker = None
            if extension_launch_error is None:
                service_worker = _wait_for_extension_worker(context, timeout_s=6.0)
            browser_version = None
            try:
                if context.browser is not None:
                    browser_version = context.browser.version
            except Exception:
                browser_version = None
            browser_product = _browser_product(context, page)
            yield EdgeLiveSession(
                page=page,
                base_url=base_url,
                cross_url=cross_url,
                browser_version=browser_version,
                browser_product=browser_product,
                extension_launch_error=extension_launch_error,
                service_worker=service_worker,
                page_errors=page_errors,
                console_errors=console_errors,
            )
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            for server, thread, _url in servers:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)
            for profile_dir in profile_dirs:
                shutil.rmtree(profile_dir, ignore_errors=True)


def test_isolated_edge_extension_manifest_and_service_worker(edge_live: EdgeLiveSession) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["name"] == "tkydive Companion"
    assert manifest["version"] == "0.1.0"
    assert manifest["background"] == {"service_worker": "background.js", "type": "module"}
    assert manifest["permissions"] == ["activeTab", "scripting", "nativeMessaging"]
    assert "host_permissions" not in manifest
    assert "content_scripts" not in manifest
    assert "web_accessible_resources" not in manifest
    for icon in (*manifest["icons"].values(), *manifest["action"]["default_icon"].values()):
        icon_path = EXTENSION_DIR / icon
        assert icon_path.is_file(), icon_path
        assert icon_path.stat().st_size > 0
    assert edge_live.browser_product is not None, "Browser.getVersion returned no product"
    assert edge_live.browser_product.startswith("Edg/"), edge_live.browser_product

    if edge_live.extension_launch_error is not None:
        pytest.skip(
            "Microsoft Edge rejected launch with extension flags "
            f"({edge_live.extension_launch_error}); extension service worker checks skipped."
        )
    if edge_live.service_worker is None:
        pytest.skip(
            "Microsoft Edge did not start the side-loaded extension service worker; "
            "extension loading is likely unavailable in this session. "
            "Real page DOM function checks still run."
        )

    worker = edge_live.service_worker
    parsed = urlsplit(worker.url)
    assert parsed.scheme == "chrome-extension"
    assert re.fullmatch(r"[a-p]{32}", parsed.netloc)
    assert parsed.path == "/background.js"

    runtime_manifest = worker.evaluate("chrome.runtime.getManifest()")
    assert runtime_manifest["manifest_version"] == manifest["manifest_version"]
    assert runtime_manifest["name"] == manifest["name"]
    assert runtime_manifest["version"] == manifest["version"]
    assert runtime_manifest["background"] == manifest["background"]
    assert runtime_manifest["action"] == manifest["action"]
    assert set(runtime_manifest["permissions"]) == set(manifest["permissions"])
    assert "host_permissions" not in runtime_manifest

    runtime_permissions = worker.evaluate("chrome.permissions.getAll()")
    assert set(runtime_permissions["permissions"]) == {"activeTab", "scripting", "nativeMessaging"}
    assert runtime_permissions["origins"] == []

    # Top-level background.js executed and imported dom.js without startup errors.
    assert worker.evaluate("chrome.action.onClicked.hasListeners()") is True
    assert worker.evaluate("chrome.tabs.onActivated.hasListeners()") is True
    assert worker.evaluate("chrome.tabs.onUpdated.hasListeners()") is True
    assert worker.evaluate("chrome.tabs.onRemoved.hasListeners()") is True
    assert worker.evaluate("typeof chrome.scripting.executeScript") == "function"
    assert worker.evaluate("typeof chrome.runtime.connectNative") == "function"


def test_real_dom_js_functions_on_isolated_edge_page(edge_live: EdgeLiveSession) -> None:
    page = edge_live.page
    base_url = edge_live.base_url
    cross_url = edge_live.cross_url

    page.goto(f"{base_url}/?token=url-secret-456#frag", wait_until="load")
    assert page.title() == "Home"
    assert page.locator("input[type=password]").input_value() == "pw-super-secret-123"

    # Execute the unmodified extension/dom.js as a real ES module in the real page.
    exported = page.evaluate(
        """async (url) => {
            const dom = await import(url);
            window.__tkydiveDom = dom;
            return Object.keys(dom).sort();
        }""",
        f"{base_url}/dom.js",
    )
    assert exported == [
        "LIMITS",
        "cleanText",
        "inspectPage",
        "isVisible",
        "linkName",
        "originOf",
        "resolveFollowLink",
        "sanitizeUrl",
        "scrollPage",
        "waitForVisibleText",
    ]
    assert page.evaluate("window.__tkydiveDom.LIMITS.MAX_SCROLL_PX") == 2400

    inspected = page.evaluate("() => window.__tkydiveDom.inspectPage({ limit: 30, scan: 300 })")
    assert inspected == {
        "title": "Home",
        "url": f"{base_url}/",
        "links": [
            {"name": "Page Two", "url": f"{base_url}/page2"},
            {"name": "External", "url": f"{cross_url}/other"},
            {"name": "Download", "url": None},
            {"name": "JS", "url": None},
            {"name": "Blank", "url": f"{base_url}/page2"},
            {"name": "Creds", "url": f"{base_url}/page2"},
        ],
        "buttons": ["Submit"],
        "truncated": False,
    }
    inspected_json = json.dumps(inspected)
    for secret in ("pw-super-secret-123", "url-secret-456", "pw-link-secret", "secret"):
        assert secret not in inspected_json

    sanitized = page.evaluate(
        "() => window.__tkydiveDom.sanitizeUrl("
        "'http://user:pw-url-secret@127.0.0.1:1234/x?token=url-secret-456#frag')"
    )
    assert sanitized == "http://127.0.0.1:1234/x"
    assert "secret" not in sanitized

    scroll = page.evaluate(
        """() => {
            const dom = window.__tkydiveDom;
            window.scrollTo(0, 0);
            const step = dom.scrollPage('down', 1);
            const two = dom.scrollPage('down', 2);
            const back = dom.scrollPage('up', 3);
            const bottom1 = dom.scrollPage('down', 3);
            const bottom2 = dom.scrollPage('down', 3);
            return {
                innerHeight: window.innerHeight,
                step,
                two,
                back,
                bottom1,
                bottom2,
                badSteps: dom.scrollPage('down', 4),
                badDirection: dom.scrollPage('sideways', 1),
                badZero: dom.scrollPage('down', 0),
            };
        }"""
    )
    assert scroll["innerHeight"] == 600
    assert scroll["step"]["scroll_y"] == 480
    assert scroll["step"]["at_top"] is False
    assert scroll["step"]["at_bottom"] is False
    assert scroll["step"]["title"] == "Home"
    assert scroll["step"]["url"] == f"{base_url}/"
    assert scroll["two"]["scroll_y"] == 1440
    assert scroll["back"]["scroll_y"] == 0
    assert scroll["back"]["at_top"] is True
    assert scroll["bottom1"]["scroll_y"] == 1440
    assert scroll["bottom1"]["at_bottom"] is False
    assert scroll["bottom2"]["at_bottom"] is True
    assert scroll["bottom2"]["scroll_y"] > scroll["bottom1"]["scroll_y"]
    assert scroll["badSteps"] == {"error": "ValidationError"}
    assert scroll["badDirection"] == {"error": "ValidationError"}
    assert scroll["badZero"] == {"error": "ValidationError"}

    wait_result = page.evaluate(
        """async () => {
            const dom = window.__tkydiveDom;
            const started = Date.now();
            const pending = new Promise((resolve) => setTimeout(() => {
                const el = document.createElement('div');
                el.textContent = 'Delayed visible text';
                document.body.appendChild(el);
                resolve();
            }, 300));
            const found = await dom.waitForVisibleText('Delayed visible text', 2500);
            await pending;
            const delayed_elapsed_ms = Date.now() - started;
            const normalized = await dom.waitForVisibleText('Welcome   to page two', 200);
            const missing_started = Date.now();
            const missing = await dom.waitForVisibleText('text that never appears', 150);
            const missing_elapsed_ms = Date.now() - missing_started;
            const empty = await dom.waitForVisibleText('', 200);
            return { found, delayed_elapsed_ms, normalized, missing, missing_elapsed_ms, empty };
        }"""
    )
    assert wait_result["found"]["found"] is True
    assert wait_result["found"]["title"] == "Home"
    assert wait_result["found"]["url"] == f"{base_url}/"
    assert wait_result["delayed_elapsed_ms"] >= 250
    assert wait_result["normalized"]["found"] is True
    assert wait_result["missing"]["found"] is False
    assert wait_result["missing_elapsed_ms"] >= 100
    assert wait_result["empty"]["found"] is False

    follow = page.evaluate(
        """() => {
            const dom = window.__tkydiveDom;
            return {
                same: dom.resolveFollowLink('Page Two'),
                hidden: dom.resolveFollowLink('Hidden'),
                missing: dom.resolveFollowLink('Missing'),
                download: dom.resolveFollowLink('Download'),
                js: dom.resolveFollowLink('JS'),
                blank: dom.resolveFollowLink('Blank'),
                creds: dom.resolveFollowLink('Creds'),
                cross: dom.resolveFollowLink('External'),
            };
        }"""
    )
    assert follow["same"] == {"url": f"{base_url}/page2?secret=1#frag", "title": "Home"}
    assert follow["hidden"] == {"error": "LinkNotFound"}
    assert follow["missing"] == {"error": "LinkNotFound"}
    assert follow["download"] == {"error": "DownloadBlocked"}
    assert follow["js"] == {"error": "InvalidLink"}
    assert follow["blank"] == {"error": "InvalidLink"}
    assert follow["creds"] == {"error": "InvalidLink"}
    assert follow["cross"] == {"error": "CrossOriginLink"}
    assert "pw-link-secret" not in json.dumps(follow)

    assert edge_live.page_errors == []
