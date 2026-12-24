"""Widgets probe for DataTables pagination, jQuery UI accordion and Chart.js.

Reuses the isolated temp-home headless Edge configuration and cleanup pattern
from ``scripts/tkydive_map_probe.py`` with ``allow_interaction=True``. Every
page action (open, wait_text, inspect, click) goes through
``BrowserController.handle``; Playwright is used only for read-only frame/DOM
state snapshots, element diagnostics and ``canvas`` screenshot pixel hashing.
The three sites are independent: an exception on one still lets the others
run. No logins, downloads, or production-file writes.

Run from the repository root:

    .venv/Scripts/python.exe scripts/tkydive_widgets_probe.py
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tkydive.browser import BrowserController, sanitize_url  # noqa: E402
from tkydive.desktop import FakeDesktop  # noqa: E402
from tkydive.manager import TaskManager  # noqa: E402
from universal_computer.config import AppConfig  # noqa: E402

DATATABLES_URL = (
    "https://datatables.net/examples/core/basic_init/zero_configuration.html"
)
JQUERYUI_ACCORDION_URL = "https://jqueryui.com/accordion/"
JQUERYUI_ACCORDION_FRAME_URL = (
    "https://jqueryui.com/resources/demos/accordion/default.html"
)
CHARTJS_URL = "https://www.chartjs.org/docs/latest/samples/bar/vertical.html"
WAIT_TEXT_TIMEOUT_S = 10.0
ACCORDION_WAIT_TEXT_TIMEOUT_S = 15.0
ACCORDION_STATE_TIMEOUT_S = 3.0
ACCORDION_STATE_POLL_S = 0.1
READONLY_EVALUATE_TIMEOUT_S = 2.0
CHARTJS_SETTLE_S = 5.0
CHARTJS_RANDOMIZE_SELECTOR = (
    'a.chart-action:not([href]):not([role]):text-is("Randomize")'
)
CANVAS_STABLE_POLL_S = 0.25
CANVAS_STABLE_REQUIRED = 3
CANVAS_STABLE_TIMEOUT_S = 4.0
CANVAS_SCREENSHOT_TIMEOUT_MS = 3000


def _summarize(value: Any, limit: int = 800) -> str:
    if hasattr(value, "model_dump"):
        try:
            value = value.model_dump()
        except Exception:
            pass
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = repr(value)
    return text if len(text) <= limit else text[:limit] + "...<truncated>"


def _result_ok(result: Any) -> bool:
    if isinstance(result, dict):
        if "ok" in result:
            return bool(result["ok"])
        if "error" in result and result["error"]:
            return False
    return True


def _ms_since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 1)


def _is_http200_empty_readiness(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    return result.get("status") == 200 and result.get("readiness") == "empty"


async def _handle(controller: BrowserController, payload: dict[str, Any]) -> Any:
    """Call ``controller.handle`` regardless of dict/kwargs signature."""
    fn = controller.handle
    params = list(inspect.signature(fn).parameters.values())
    names = {p.name for p in params}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    if "action" in names or has_var_kw:
        result = fn(**payload)
    else:
        result = fn(payload)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _canvas_hash(controller: BrowserController) -> tuple[str | None, str]:
    """Read-only screenshot hash of the first canvas via the current page."""
    started = time.perf_counter()
    try:
        page = controller._current_page()[0]
        count = await page.locator("canvas").count()
        if not count:
            return None, f"no canvas found ({_ms_since(started)} ms)"
        data = await page.locator("canvas").first.screenshot(
            timeout=CANVAS_SCREENSHOT_TIMEOUT_MS
        )
        digest = hashlib.sha256(data).hexdigest()
        return digest, (
            f"{len(data)} bytes sha256={digest[:16]} "
            f"({_ms_since(started)} ms)"
        )
    except Exception as exc:
        return None, f"error {type(exc).__name__}: {exc}"


_ACCORDION_STATE_JS = r"""() => {
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
  const rectOf = (el) => {
    try {
      const rect = el.getBoundingClientRect();
      const round = (value) => Math.round(Number(value) * 10) / 10;
      return [round(rect.left), round(rect.top), round(rect.width), round(rect.height)];
    } catch (e) {
      return null;
    }
  };
  const styleOf = (el) => {
    try {
      const style = window.getComputedStyle(el);
      if (!style) return null;
      return {
        display: style.display,
        visibility: style.visibility,
        opacity: style.opacity
      };
    } catch (e) {
      return null;
    }
  };
  const isVisible = (el) => {
    try {
      if (!el || typeof el.getBoundingClientRect !== 'function') return false;
      const rect = el.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return false;
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (
        style.display === 'none' ||
        style.visibility === 'hidden' ||
        style.visibility === 'collapse' ||
        style.opacity === '0'
      ) {
        return false;
      }
      return true;
    } catch (e) {
      return false;
    }
  };
  const describe = (el) => {
    if (!el) return null;
    const style = styleOf(el) || {};
    const className = typeof el.className === 'string'
      ? el.className
      : String((el.getAttribute && el.getAttribute('class')) || '');
    return {
      tag: String(el.tagName || '').toUpperCase(),
      id: el.id || null,
      role: el.getAttribute ? el.getAttribute('role') : null,
      className: className,
      text: clean(el.innerText || el.textContent || '').slice(0, 160),
      ariaExpanded: el.getAttribute ? el.getAttribute('aria-expanded') : null,
      ariaSelected: el.getAttribute ? el.getAttribute('aria-selected') : null,
      ariaHidden: el.getAttribute ? el.getAttribute('aria-hidden') : null,
      ariaControls: el.getAttribute ? el.getAttribute('aria-controls') : null,
      display: style.display || null,
      visibility: style.visibility || null,
      opacity: style.opacity || null,
      rect: rectOf(el),
      visible: isVisible(el)
    };
  };
  const headerSelector = 'h1, h2, h3, h4, h5, h6, [role="tab"], .ui-accordion-header';
  let header = null;
  const headers = Array.from(document.querySelectorAll(headerSelector));
  for (const el of headers) {
    if (clean(el.innerText || el.textContent || '') === 'Section 2') {
      header = el;
      break;
    }
  }
  if (!header) {
    const nodes = document.querySelectorAll('#accordion *, [role="tab"]');
    const max = Math.min(nodes.length, 200);
    for (let i = 0; i < max; i++) {
      const el = nodes[i];
      if (clean(el.innerText || el.textContent || '') === 'Section 2') {
        header = el;
        break;
      }
    }
  }
  let panel = null;
  if (header) {
    const controls = header.getAttribute && header.getAttribute('aria-controls');
    if (controls) {
      try {
        panel = document.getElementById(controls);
      } catch (e) {
        panel = null;
      }
    }
    if (!panel && header.nextElementSibling) panel = header.nextElementSibling;
  }
  const headerInfo = describe(header);
  const panelInfo = describe(panel);
  let headerState = 'missing';
  if (headerInfo) {
    const tokens = String(headerInfo.className || '').toLowerCase().split(/\s+/);
    if (
      headerInfo.ariaExpanded === 'true' ||
      headerInfo.ariaSelected === 'true' ||
      tokens.indexOf('ui-state-active') !== -1 ||
      tokens.indexOf('ui-accordion-header-active') !== -1
    ) {
      headerState = 'expanded';
    } else if (
      headerInfo.ariaExpanded === 'false' ||
      headerInfo.ariaSelected === 'false' ||
      tokens.indexOf('ui-accordion-header-collapsed') !== -1 ||
      tokens.indexOf('ui-state-default') !== -1
    ) {
      headerState = 'collapsed';
    } else {
      headerState = 'unknown';
    }
  }
  const panelVisible = !!(
    panelInfo &&
    panelInfo.visible &&
    panelInfo.ariaHidden !== 'true'
  );
  return {
    title: typeof document.title === 'string' ? document.title.slice(0, 200) : '',
    found: !!header,
    header: headerInfo,
    panel: panelInfo,
    headerState: headerState,
    panelVisible: panelVisible
  };
}"""

_RANDOMIZE_DIAGNOSTICS_JS = r"""() => {
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
  const rectOf = (el) => {
    try {
      const rect = el.getBoundingClientRect();
      const round = (value) => Math.round(Number(value) * 10) / 10;
      return [round(rect.left), round(rect.top), round(rect.width), round(rect.height)];
    } catch (e) {
      return null;
    }
  };
  const isVisible = (el) => {
    try {
      if (!el || typeof el.getBoundingClientRect !== 'function') return false;
      const rect = el.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return false;
      let cur = el;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 30) {
        const style = window.getComputedStyle(cur);
        if (!style) return false;
        if (
          style.display === 'none' ||
          style.visibility === 'hidden' ||
          style.visibility === 'collapse' ||
          style.opacity === '0'
        ) {
          return false;
        }
        cur = cur.parentElement;
        depth += 1;
      }
      return true;
    } catch (e) {
      return false;
    }
  };
  const describe = (el) => {
    if (!el) return null;
    const style = (() => {
      try {
        return window.getComputedStyle(el);
      } catch (e) {
        return null;
      }
    })();
    const className = typeof el.className === 'string'
      ? el.className
      : String((el.getAttribute && el.getAttribute('class')) || '');
    const rawHref = el.getAttribute ? el.getAttribute('href') : null;
    const hrefState = rawHref === null
      ? 'missing'
      : (rawHref === '' ? 'empty' : (rawHref === '#' ? 'hash-only' : 'other'));
    const hasTarget = !!(el.getAttribute && el.getAttribute('target') !== null);
    const hasDownload = !!(el.getAttribute && el.getAttribute('download') !== null);
    return {
      tag: String(el.tagName || '').toUpperCase(),
      role: el.getAttribute ? el.getAttribute('role') : null,
      className: className,
      id: el.id || null,
      type: el.getAttribute ? el.getAttribute('type') : null,
      hrefState: hrefState,
      hasTarget: hasTarget,
      hasDownload: hasDownload,
      text: clean(el.innerText || el.textContent || '').slice(0, 120),
      ariaLabel: el.getAttribute ? el.getAttribute('aria-label') : null,
      visible: isVisible(el),
      display: style ? style.display : null,
      visibility: style ? style.visibility : null,
      opacity: style ? style.opacity : null,
      rect: rectOf(el),
      disabled: !!(
        el.disabled ||
        (el.getAttribute && el.getAttribute('aria-disabled') === 'true')
      )
    };
  };
  const seen = [];
  const add = (el) => {
    if (!el || seen.indexOf(el) !== -1) return;
    seen.push(el);
  };
  const selector = [
    'button',
    '[role="button"]',
    'input[type="button"]',
    'input[type="submit"]',
    'a',
    '[onclick]',
    '[class*="btn"]',
    '[class*="button"]'
  ].join(', ');
  let nodes = [];
  try {
    nodes = Array.from(document.querySelectorAll(selector));
  } catch (e) {
    nodes = [];
  }
  for (const el of nodes) {
    const text = clean(el.innerText || el.textContent || '');
    const aria = clean((el.getAttribute && el.getAttribute('aria-label')) || '');
    const value = String(el.tagName || '').toUpperCase() === 'INPUT'
      ? clean(el.value || '')
      : '';
    if (text === 'Randomize' || aria === 'Randomize' || value === 'Randomize') {
      add(el);
    }
  }
  if (!seen.length) {
    let all = [];
    try {
      all = Array.from(document.querySelectorAll('body *'));
    } catch (e) {
      all = [];
    }
    const max = Math.min(all.length, 5000);
    for (let i = 0; i < max; i++) {
      const el = all[i];
      if (el.children && el.children.length > 0) continue;
      if (clean(el.textContent || '') === 'Randomize') {
        add(el);
      }
    }
  }
  const withAncestors = [];
  for (const el of seen) {
    if (withAncestors.indexOf(el) === -1) withAncestors.push(el);
    let parent = el.parentElement;
    let depth = 0;
    while (parent && depth < 3) {
      const tag = String(parent.tagName || '').toUpperCase();
      const role = clean((parent.getAttribute && parent.getAttribute('role')) || '');
      if (tag === 'BUTTON' || role === 'button') {
        if (withAncestors.indexOf(parent) === -1) withAncestors.push(parent);
        break;
      }
      parent = parent.parentElement;
      depth += 1;
    }
    if (withAncestors.length >= 20) break;
  }
  const matches = withAncestors.slice(0, 20).map(describe).filter(Boolean);
  return {matches: matches, totalMatches: withAncestors.length};
}"""


def _child_frames(page: Any) -> list[Any]:
    try:
        main = page.main_frame
        frames = getattr(main, "child_frames", None)
        if callable(frames):
            frames = frames()
        if frames is not None:
            return list(frames)
    except Exception:
        pass
    try:
        return list(page.frames)
    except Exception:
        return []


def _find_child_frame(page: Any, frame_url: str) -> Any | None:
    for frame in _child_frames(page):
        try:
            actual = sanitize_url(getattr(frame, "url", "") or "")
        except Exception:
            actual = ""
        if actual == frame_url:
            return frame
    return None


async def _accordion_state(
    controller: BrowserController, frame_url: str
) -> dict[str, Any]:
    """Read-only accordion snapshot of the target child frame."""
    started = time.perf_counter()
    try:
        page = controller._current_page()[0]
        frame = _find_child_frame(page, frame_url)
        if frame is None:
            return {
                "ok": False,
                "found": False,
                "error": "no direct child frame matched frame_url",
                "ms": _ms_since(started),
            }
        data = await asyncio.wait_for(
            frame.evaluate(_ACCORDION_STATE_JS),
            timeout=READONLY_EVALUATE_TIMEOUT_S,
        )
        if not isinstance(data, dict):
            return {
                "ok": False,
                "found": False,
                "error": "accordion state did not return an object",
                "ms": _ms_since(started),
            }
        data["ok"] = True
        data["frame_url"] = frame_url
        data["ms"] = _ms_since(started)
        return data
    except Exception as exc:
        return {
            "ok": False,
            "found": False,
            "error": f"{type(exc).__name__}: {exc}",
            "ms": _ms_since(started),
        }


def _accordion_state_matches(state: Any, wanted: str) -> bool:
    if not isinstance(state, dict) or state.get("ok") is not True:
        return False
    if state.get("found") is not True:
        return False
    if wanted == "collapsed":
        return (
            state.get("headerState") == "collapsed"
            and state.get("panelVisible") is False
        )
    if wanted == "expanded":
        header = state.get("header")
        aria_expanded = (
            header.get("ariaExpanded") if isinstance(header, dict) else None
        )
        return state.get("panelVisible") is True and aria_expanded == "true"
    return False


async def _wait_accordion_state(
    controller: BrowserController,
    frame_url: str,
    wanted: str,
    timeout_s: float = ACCORDION_STATE_TIMEOUT_S,
) -> dict[str, Any]:
    deadline = time.perf_counter() + timeout_s
    last: dict[str, Any] = {}
    while True:
        last = await _accordion_state(controller, frame_url)
        if _accordion_state_matches(last, wanted):
            return last
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return last
        await asyncio.sleep(min(ACCORDION_STATE_POLL_S, remaining))


async def _randomize_diagnostics(controller: BrowserController) -> dict[str, Any]:
    """Read-only diagnostics for the Chart.js Randomize control."""
    started = time.perf_counter()
    try:
        page = controller._current_page()[0]
        data = await asyncio.wait_for(
            page.evaluate(_RANDOMIZE_DIAGNOSTICS_JS),
            timeout=READONLY_EVALUATE_TIMEOUT_S,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "matches": [],
            "ms": _ms_since(started),
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "error": "diagnostics did not return an object",
            "matches": [],
            "ms": _ms_since(started),
        }
    matches = data.get("matches")
    if not isinstance(matches, list):
        matches = []
    return {
        "ok": True,
        "matches": matches,
        "total": data.get("totalMatches", len(matches)),
        "ms": _ms_since(started),
    }


async def _probe_datatables(controller: BrowserController) -> dict[str, Any]:
    site_started = time.perf_counter()
    steps: dict[str, Any] = {}

    t = time.perf_counter()
    result = await _handle(controller, {"action": "open", "url": DATATABLES_URL})
    elapsed = _ms_since(t)
    ok_open = _result_ok(result)
    empty_after_http200 = _is_http200_empty_readiness(result)
    open_accepted = ok_open or empty_after_http200
    steps["open"] = {
        "ok": open_accepted,
        "raw_ok": ok_open,
        "ms": elapsed,
    }
    print(
        f"datatables open: ok={ok_open} accepted={open_accepted} {elapsed} ms "
        f"{_summarize(result, 400)}"
    )
    if not open_accepted:
        return {
            "site": "datatables",
            "ok": False,
            "elapsed_ms": _ms_since(site_started),
            "steps": steps,
        }
    if empty_after_http200:
        print("datatables open: HTTP 200 readiness empty; keeping current page")

    url_ok = isinstance(result, dict) and result.get("url") == DATATABLES_URL
    steps["url check"] = {"ok": url_ok}
    print(f"datatables url check: ok={url_ok}")
    if not url_ok:
        return {
            "site": "datatables",
            "ok": False,
            "elapsed_ms": _ms_since(site_started),
            "steps": steps,
        }

    ok = True
    t = time.perf_counter()
    result = await _handle(
        controller,
        {"action": "wait_text", "text": "Showing 1", "timeout_s": WAIT_TEXT_TIMEOUT_S},
    )
    elapsed = _ms_since(t)
    showing1_ok = _result_ok(result)
    ok = ok and showing1_ok
    steps["wait_text Showing 1"] = {"ok": showing1_ok, "ms": elapsed}
    print(
        f"datatables wait_text 'Showing 1': ok={showing1_ok} {elapsed} ms "
        f"{_summarize(result, 300)}"
    )

    if url_ok and showing1_ok:
        # Read-only pagination diagnostics via the current page; no Playwright clicks.
        try:
            page = controller._current_page()[0]
            controls = await page.locator("button[data-dt-idx]").evaluate_all(
                """els => els.map(e => ({
                    tag: (e.tagName || '').toUpperCase(),
                    textContent: (e.textContent || '').trim(),
                    role: e.getAttribute('role'),
                    ariaLabel: e.getAttribute('aria-label'),
                    dtIdx: e.getAttribute('data-dt-idx')
                }))"""
            )
            if not isinstance(controls, list):
                controls = []
            controls_ok = True
        except Exception as exc:
            controls = []
            controls_ok = False
            print(f"datatables pagination probe error: {type(exc).__name__}: {exc}")
        if controls_ok:
            print(f"datatables pagination controls: {_summarize(controls, 1500)}")
            for control in controls:
                print(f"datatables pagination control: {_summarize(control, 300)}")
        steps["pagination controls"] = {"ok": controls_ok, "controls": controls}
        ok = ok and controls_ok

        target = next(
            (
                c
                for c in controls
                if isinstance(c, dict) and str(c.get("textContent")) == "2"
            ),
            None,
        )
        if target is None:
            target = next(
                (
                    c
                    for c in controls
                    if isinstance(c, dict) and str(c.get("dtIdx")) == "2"
                ),
                None,
            )

        click_allowed = False
        click_name = "2"
        skip_reason = ""
        if target is None:
            skip_reason = "no pagination button matching textContent/data-dt-idx '2'"
            print(f"datatables skip click '2': {skip_reason}")
        else:
            raw_tag = target.get("tag")
            tag = raw_tag.strip().upper() if isinstance(raw_tag, str) else ""
            raw_role = target.get("role")
            role = raw_role.strip().lower() if isinstance(raw_role, str) else None
            raw_label = target.get("ariaLabel")
            aria_label = raw_label.strip() if isinstance(raw_label, str) else ""
            # DataTables renders real <button role="link"> page numbers; accept
            # only a real BUTTON element with an allowed role.
            if tag == "BUTTON" and role in (None, "", "button", "link"):
                click_allowed = True
                click_name = aria_label or "2"
            else:
                skip_reason = f"unsupported element tag {tag!r} role {role!r}"
                print(f"datatables skip click '2': {skip_reason}")

        if click_allowed:
            t = time.perf_counter()
            result = await _handle(controller, {"action": "click", "name": click_name})
            elapsed = _ms_since(t)
            ok_step = _result_ok(result)
            ok = ok and ok_step
            steps["click 2"] = {
                "ok": ok_step,
                "ms": elapsed,
                "name": click_name,
                "target": target,
            }
            print(
                f"datatables click {click_name!r}: ok={ok_step} {elapsed} ms "
                f"{_summarize(result, 300)}"
            )
        else:
            ok_step = False
            ok = False
            steps["click 2"] = {
                "ok": False,
                "skipped": True,
                "reason": skip_reason,
                "target": target,
            }

        if click_allowed and ok_step:
            t = time.perf_counter()
            result = await _handle(
                controller,
                {
                    "action": "wait_text",
                    "text": "Showing 11",
                    "timeout_s": WAIT_TEXT_TIMEOUT_S,
                },
            )
            elapsed = _ms_since(t)
            ok_step = _result_ok(result)
            ok = ok and ok_step
            steps["wait_text Showing 11"] = {"ok": ok_step, "ms": elapsed}
            print(
                f"datatables wait_text 'Showing 11': ok={ok_step} {elapsed} ms "
                f"{_summarize(result, 300)}"
            )
        else:
            print("datatables skip wait_text 'Showing 11': click '2' not succeeded")
    else:
        print("datatables skip click '2': URL or 'Showing 1' not confirmed")
        ok = False

    print(
        "datatables RESULT:",
        "PASS" if ok else "FAIL",
        f"({_ms_since(site_started)} ms)",
    )
    return {
        "site": "datatables",
        "ok": ok,
        "elapsed_ms": _ms_since(site_started),
        "steps": steps,
    }


async def _probe_jqueryui_accordion(
    controller: BrowserController,
) -> dict[str, Any]:
    site_started = time.perf_counter()
    steps: dict[str, Any] = {}

    t = time.perf_counter()
    result = await _handle(
        controller, {"action": "open", "url": JQUERYUI_ACCORDION_URL}
    )
    elapsed = _ms_since(t)
    ok_open = _result_ok(result)
    empty_after_http200 = _is_http200_empty_readiness(result)
    open_accepted = ok_open or empty_after_http200
    steps["open"] = {
        "ok": open_accepted,
        "raw_ok": ok_open,
        "initial_timeout": empty_after_http200,
        "ms": elapsed,
    }
    print(
        f"jqueryui accordion open: ok={ok_open} accepted={open_accepted} "
        f"initial_timeout={empty_after_http200} "
        f"{elapsed} ms {_summarize(result, 400)}"
    )
    if not open_accepted:
        return {
            "site": "jqueryui_accordion",
            "ok": False,
            "elapsed_ms": _ms_since(site_started),
            "steps": steps,
        }
    if empty_after_http200:
        print(
            "jqueryui accordion open: HTTP 200 readiness empty; keeping current page"
        )

    url_ok = (
        isinstance(result, dict) and result.get("url") == JQUERYUI_ACCORDION_URL
    )
    steps["url check"] = {"ok": url_ok}
    print(f"jqueryui accordion url check: ok={url_ok}")
    if not url_ok:
        return {
            "site": "jqueryui_accordion",
            "ok": False,
            "elapsed_ms": _ms_since(site_started),
            "steps": steps,
        }

    t = time.perf_counter()
    wait_result = await _handle(
        controller,
        {
            "action": "wait_text",
            "text": "Section 2",
            "frame_url": JQUERYUI_ACCORDION_FRAME_URL,
            "timeout_s": ACCORDION_WAIT_TEXT_TIMEOUT_S,
        },
    )
    elapsed = _ms_since(t)
    ok_wait = _result_ok(wait_result)
    steps["wait_text Section 2 frame"] = {"ok": ok_wait, "ms": elapsed}
    print(
        f"jqueryui accordion wait_text 'Section 2' frame: ok={ok_wait} "
        f"{elapsed} ms {_summarize(wait_result, 400)}"
    )

    t = time.perf_counter()
    inspect_result = await _handle(
        controller,
        {
            "action": "inspect",
            "frame_url": JQUERYUI_ACCORDION_FRAME_URL,
        },
    )
    elapsed = _ms_since(t)
    ok_inspect = _result_ok(inspect_result)
    steps["inspect frame"] = {"ok": ok_inspect, "ms": elapsed}
    print(
        f"jqueryui accordion inspect frame: ok={ok_inspect} {elapsed} ms "
        f"{_summarize(inspect_result, 500)}"
    )

    before = await _wait_accordion_state(
        controller, JQUERYUI_ACCORDION_FRAME_URL, "collapsed"
    )
    before_ok = _accordion_state_matches(before, "collapsed")
    steps["state before"] = {"ok": before_ok, "state": before}
    print(
        "jqueryui accordion state before: "
        f"ok={before_ok} {_summarize(before, 800)}"
    )

    click_ok = False
    click_result: Any = None
    if ok_wait and ok_inspect:
        t = time.perf_counter()
        click_result = await _handle(
            controller,
            {
                "action": "click",
                "name": "Section 2",
                "frame_url": JQUERYUI_ACCORDION_FRAME_URL,
            },
        )
        elapsed = _ms_since(t)
        click_ok = _result_ok(click_result)
        steps["click Section 2"] = {
            "ok": click_ok,
            "ms": elapsed,
            "name": "Section 2",
            "frame_url": JQUERYUI_ACCORDION_FRAME_URL,
        }
        print(
            f"jqueryui accordion click 'Section 2' in frame: ok={click_ok} "
            f"{elapsed} ms {_summarize(click_result, 400)}"
        )
    else:
        print(
            "jqueryui accordion skip click 'Section 2': "
            "wait_text or inspect not confirmed"
        )
        steps["click Section 2"] = {
            "ok": False,
            "skipped": True,
            "reason": "wait_text or inspect not confirmed",
        }

    if click_ok:
        after = await _wait_accordion_state(
            controller, JQUERYUI_ACCORDION_FRAME_URL, "expanded"
        )
    else:
        after = await _accordion_state(controller, JQUERYUI_ACCORDION_FRAME_URL)
    after_ok = _accordion_state_matches(after, "expanded")
    steps["state after"] = {"ok": after_ok, "state": after}
    print(
        "jqueryui accordion state after: "
        f"ok={after_ok} {_summarize(after, 800)}"
    )

    target_frame_ok = all(
        isinstance(item, dict)
        and item.get("frame_url") == JQUERYUI_ACCORDION_FRAME_URL
        for item in (wait_result, inspect_result, click_result, before, after)
    )
    interaction_ok = (
        url_ok
        and target_frame_ok
        and ok_wait
        and ok_inspect
        and before_ok
        and click_ok
        and after_ok
    )
    # An initial HTTP 200/readiness empty navigation is reported separately;
    # the interaction passes when the confirmed URL, frame, state and click
    # checks above all succeed.
    ok = interaction_ok and open_accepted
    print(
        "jqueryui accordion RESULT:",
        "PASS" if ok else "FAIL",
        f"interaction_ok={interaction_ok}",
        f"initial_timeout={empty_after_http200}",
        f"click_ok={click_ok} before_ok={before_ok} after_ok={after_ok}",
        f"target_frame_ok={target_frame_ok}",
        f"({_ms_since(site_started)} ms)",
    )
    return {
        "site": "jqueryui_accordion",
        "ok": ok,
        "interaction_ok": interaction_ok,
        "initial_timeout": empty_after_http200,
        "elapsed_ms": _ms_since(site_started),
        "steps": steps,
    }


async def _wait_stable_canvas_hash(
    controller: BrowserController, phase: str
) -> dict[str, Any]:
    """Sample ``_canvas_hash`` every 250ms until 3 consecutive equal non-empty
    hashes (max 4s). Read-only; never raises."""
    started = time.perf_counter()
    deadline = started + CANVAS_STABLE_TIMEOUT_S
    samples: list[dict[str, Any]] = []
    last_hash: str | None = None
    streak = 0
    best_streak = 0
    stable_hash: str | None = None
    while time.perf_counter() < deadline:
        digest, digest_note = await _canvas_hash(controller)
        samples.append(
            {
                "ms": _ms_since(started),
                "sha256": digest,
                "note": digest_note,
            }
        )
        if digest is None:
            last_hash = None
            streak = 0
        elif digest == last_hash:
            streak += 1
        else:
            last_hash = digest
            streak = 1
        if streak > best_streak:
            best_streak = streak
        if streak >= CANVAS_STABLE_REQUIRED:
            stable_hash = digest
            break
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        await asyncio.sleep(min(CANVAS_STABLE_POLL_S, remaining))
    elapsed = _ms_since(started)
    stable = stable_hash is not None
    if stable:
        status = (
            f"stable after {len(samples)} samples "
            f"(best streak {best_streak}, {elapsed} ms)"
        )
    else:
        status = (
            f"unstable: no {CANVAS_STABLE_REQUIRED} consecutive equal non-empty "
            f"hashes within {CANVAS_STABLE_TIMEOUT_S:.1f}s "
            f"({len(samples)} samples, best streak {best_streak}, {elapsed} ms)"
        )
    return {
        "ok": stable,
        "phase": phase,
        "sha256": stable_hash,
        "samples": samples,
        "sample_count": len(samples),
        "best_streak": best_streak,
        "elapsed_ms": elapsed,
        "status": status,
    }


async def _wait_chartjs_ready(controller: BrowserController) -> dict[str, Any]:
    """Read-only Playwright locator wait for the real Randomize control and a
    visible canvas, bounded by the original settle budget. Never raises."""
    started = time.perf_counter()
    deadline = started + CHARTJS_SETTLE_S
    result: dict[str, Any] = {
        "ok": False,
        "budget_s": CHARTJS_SETTLE_S,
        "randomize": {"ok": False, "ms": 0.0},
        "canvas": {"ok": False, "ms": 0.0},
    }
    try:
        page = controller._current_page()[0]
        t = time.perf_counter()
        remaining_ms = int((deadline - time.perf_counter()) * 1000)
        if remaining_ms <= 0:
            result["randomize"] = {
                "ok": False,
                "ms": 0.0,
                "error": "budget exhausted",
            }
        else:
            try:
                await page.locator(CHARTJS_RANDOMIZE_SELECTOR).first.wait_for(
                    state="visible", timeout=remaining_ms
                )
                result["randomize"] = {"ok": True, "ms": _ms_since(t)}
            except Exception as exc:
                result["randomize"] = {
                    "ok": False,
                    "ms": _ms_since(t),
                    "error": f"{type(exc).__name__}: {exc}",
                }
        t = time.perf_counter()
        remaining_ms = int((deadline - time.perf_counter()) * 1000)
        if remaining_ms <= 0:
            result["canvas"] = {
                "ok": False,
                "ms": 0.0,
                "error": "budget exhausted",
            }
        else:
            try:
                await page.locator("canvas").first.wait_for(
                    state="visible", timeout=remaining_ms
                )
                result["canvas"] = {"ok": True, "ms": _ms_since(t)}
            except Exception as exc:
                result["canvas"] = {
                    "ok": False,
                    "ms": _ms_since(t),
                    "error": f"{type(exc).__name__}: {exc}",
                }
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["ok"] = bool(
        result["randomize"].get("ok") and result["canvas"].get("ok")
    )
    result["elapsed_ms"] = _ms_since(started)
    return result


async def _probe_chartjs(controller: BrowserController) -> dict[str, Any]:
    site_started = time.perf_counter()
    steps: dict[str, Any] = {}

    t = time.perf_counter()
    result = await _handle(controller, {"action": "open", "url": CHARTJS_URL})
    elapsed = _ms_since(t)
    ok_open = _result_ok(result)
    steps["open"] = {"ok": ok_open, "ms": elapsed}
    print(f"chartjs open: ok={ok_open} {elapsed} ms {_summarize(result, 400)}")
    if not ok_open:
        return {
            "site": "chartjs",
            "ok": False,
            "pixel_changed": None,
            "elapsed_ms": _ms_since(site_started),
            "steps": steps,
        }

    wait_result = await _wait_chartjs_ready(controller)
    steps["wait ready"] = wait_result
    print(
        f"chartjs wait ready: ok={wait_result.get('ok')} "
        f"{wait_result.get('elapsed_ms')} ms "
        f"randomize={_summarize(wait_result.get('randomize'), 300)} "
        f"canvas={_summarize(wait_result.get('canvas'), 300)}"
    )

    t = time.perf_counter()
    inspect_result = await _handle(controller, {"action": "inspect"})
    elapsed = _ms_since(t)
    ok_inspect = _result_ok(inspect_result)
    steps["inspect"] = {"ok": ok_inspect, "ms": elapsed}
    print(
        f"chartjs inspect: ok={ok_inspect} {elapsed} ms "
        f"{_summarize(inspect_result, 600)}"
    )

    diagnostics = await _randomize_diagnostics(controller)
    steps["Randomize diagnostics"] = diagnostics
    print(
        f"chartjs Randomize diagnostics: ok={diagnostics.get('ok')} "
        f"{diagnostics.get('ms')} ms"
    )
    for match in diagnostics.get("matches", []):
        print(f"chartjs Randomize element: {_summarize(match, 400)}")
        if isinstance(match, dict):
            print(
                "chartjs Randomize diagnostics: "
                f"hrefState={match.get('hrefState')} "
                f"hasTarget={match.get('hasTarget')} "
                f"hasDownload={match.get('hasDownload')}"
            )
    if not diagnostics.get("ok"):
        print(f"chartjs Randomize diagnostics error: {diagnostics.get('error')}")

    before_sample = await _wait_stable_canvas_hash(controller, "before")
    steps["canvas before"] = before_sample
    before_hash = before_sample.get("sha256")
    print(
        f"chartjs canvas before: {before_sample.get('status')} "
        f"sha256={before_hash[:16] if before_hash else None}"
    )

    t = time.perf_counter()
    click_result = await _handle(controller, {"action": "click", "name": "Randomize"})
    elapsed = _ms_since(t)
    ok_click = _result_ok(click_result)
    steps["click Randomize"] = {"ok": ok_click, "ms": elapsed}
    print(
        f"chartjs click 'Randomize': ok={ok_click} {elapsed} ms "
        f"{_summarize(click_result, 400)}"
    )

    after_sample = await _wait_stable_canvas_hash(controller, "after")
    steps["canvas after"] = after_sample
    after_hash = after_sample.get("sha256")
    print(
        f"chartjs canvas after: {after_sample.get('status')} "
        f"sha256={after_hash[:16] if after_hash else None}"
    )

    before_stable = bool(before_sample.get("ok"))
    after_stable = bool(after_sample.get("ok"))
    pixel_changed: bool | None = None
    if before_stable and after_stable:
        pixel_changed = before_hash != after_hash
    verification = {
        "before_sha256": before_hash,
        "after_sha256": after_hash,
        "before_stable": before_stable,
        "after_stable": after_stable,
        "before_status": before_sample.get("status"),
        "after_status": after_sample.get("status"),
        "pixel_changed": pixel_changed,
    }
    print(f"chartjs verification: {_summarize(verification, 600)}")
    steps["verification"] = verification

    chart_ok = ok_click and pixel_changed is True
    if not ok_click:
        verdict = "FAIL (click failed)"
    elif not before_stable:
        verdict = "FAIL (canvas before unstable)"
    elif not after_stable:
        verdict = "FAIL (canvas after unstable)"
    elif pixel_changed is None:
        verdict = "FAIL (pixel change unverified)"
    elif not pixel_changed:
        verdict = "FAIL (pixel unchanged)"
    else:
        verdict = "PASS"
    print(
        "chartjs RESULT:",
        verdict,
        f"click_ok={ok_click} before_stable={before_stable} "
        f"after_stable={after_stable} pixel_changed={pixel_changed}",
        f"({_ms_since(site_started)} ms)",
    )
    return {
        "site": "chartjs",
        "ok": chart_ok,
        "pixel_changed": pixel_changed,
        "before_stable": before_stable,
        "after_stable": after_stable,
        "canvas_present": before_hash is not None or after_hash is not None,
        "elapsed_ms": _ms_since(site_started),
        "steps": steps,
    }


async def _run() -> int:
    # Defaults + explicit flags isolate this run from any user config file and
    # the daily Edge profile/config.
    cfg = AppConfig()
    cfg.logging.console = False
    cfg.tkydive.execute = True
    cfg.tkydive.fake_desktop = False
    cfg.tkydive.browser.enabled = True
    cfg.tkydive.browser.headless = True
    cfg.tkydive.browser.timeout_s = 30.0
    cfg.tkydive.browser.allow_interaction = True

    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="tkydive-widgets-probe-") as tmp_home:
        cfg.persistence.home = tmp_home
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        controller = BrowserController(cfg.tkydive.browser, manager)
        try:
            for name, probe in (
                ("datatables", _probe_datatables),
                ("jqueryui_accordion", _probe_jqueryui_accordion),
                ("chartjs", _probe_chartjs),
            ):
                started = time.perf_counter()
                try:
                    results[name] = await probe(controller)
                except Exception as exc:
                    elapsed = _ms_since(started)
                    print(f"{name} EXCEPTION: {type(exc).__name__}: {exc} ({elapsed} ms)")
                    results[name] = {
                        "site": name,
                        "ok": False,
                        "pixel_changed": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        "elapsed_ms": elapsed,
                    }

            all_ok = all(bool(item.get("ok")) for item in results.values())
            summary = {
                name: {
                    "ok": item.get("ok"),
                    "elapsed_ms": item.get("elapsed_ms"),
                    "pixel_changed": item.get("pixel_changed"),
                    "interaction_ok": item.get("interaction_ok"),
                    "initial_timeout": item.get("initial_timeout"),
                    "error": item.get("error"),
                }
                for name, item in results.items()
            }
            print("RESULTS:", _summarize(summary, 1000))
            print("RESULT:", "PASS" if all_ok else "FAIL")
            return 0 if all_ok else 1
        finally:
            await controller.shutdown()
            await manager.shutdown()
            print("cleanup: controller.shutdown() + manager.shutdown()")


def main() -> int:
    try:
        return asyncio.run(_run())
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
