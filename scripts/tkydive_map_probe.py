"""Read-only tile-zoom probe for a Leaflet map.

Uses the same temporary headless Edge configuration as
``scripts/tkydive_xmind_probe.py`` (isolated temp home, no user profile) with
``allow_interaction=True``. By default it opens the public Leaflet quick-start
example; ``--homepage`` probes the public ``https://leafletjs.com/`` homepage
instead. On the homepage, non-inspect-only runs first verify that the page is
still ``https://leafletjs.com/`` and that the visible ``dialog#dialog`` appeal
contains ``Leaflet`` and ``Ukraine`` plus one visible ``Close`` button, then
click ``Close`` once through ``BrowserController.handle`` and wait for the
dialog to hide before the map checks; if that fails they stop and report the
real control tags/attributes. ``--inspect-only`` remains read-only. It waits
for visible ``Leaflet`` text, inspects, records read-only diagnostics for
``<base target>``/``<base href>``, waits until the actual map controls (zoom
in/out buttons) and loaded tiles are visible, records the ``/z/x/y.png`` zoom
level from ``.leaflet-tile-pane .leaflet-tile`` image sources via
``controller._current_page()[0]``, clicks ``Zoom in`` once through
``BrowserController.handle`` (never Playwright), and polls read-only for a
zoom-level change for at most 3 seconds. The page is never modified and all
state is cleaned up.

Run from the repository root:

    .venv/Scripts/python.exe scripts/tkydive_map_probe.py
    .venv/Scripts/python.exe scripts/tkydive_map_probe.py --homepage
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tkydive.browser import BrowserController  # noqa: E402
from tkydive.desktop import FakeDesktop  # noqa: E402
from tkydive.manager import TaskManager  # noqa: E402
from universal_computer.config import AppConfig  # noqa: E402

PAGE_URL = "https://leafletjs.com/examples/quick-start/example-basic.html"
HOMEPAGE_URL = "https://leafletjs.com/"
ZOOM_PATTERN = re.compile(r"/(\d+)/\d+/\d+\.png")
TILE_SELECTOR = ".leaflet-tile-pane .leaflet-tile"
WAIT_CHANGE_LIMIT_S = 3.0
MAP_READY_TIMEOUT_S = 15.0
DIALOG_HIDE_TIMEOUT_S = 5.0
POLL_INTERVAL_S = 0.1

_TILE_SRC_JS = r"""() => Array.from(
  document.querySelectorAll('.leaflet-tile-pane .leaflet-tile')
).map((el) => el.getAttribute('src') || el.src || '')"""

_BASE_DIAGNOSTICS_JS = r"""() => {
  const pathOf = (el) => {
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 8) {
      let part = String(cur.tagName || '').toLowerCase();
      const id = cur.getAttribute && cur.getAttribute('id');
      if (id) part += '#' + id;
      const cls = typeof cur.className === 'string' ? cur.className.trim() : '';
      if (cls && cls.split(/\s+/).length) {
        part += '.' + cls.split(/\s+/).slice(0, 3).join('.');
      }
      parts.unshift(part);
      cur = cur.parentElement;
      depth += 1;
    }
    return parts.join(' > ');
  };
  let bases = [];
  try {
    bases = Array.from(document.querySelectorAll('base'));
  } catch (e) {
    bases = [];
  }
  const entries = bases.map((node, index) => ({
    index: index,
    has_href: !!(node.hasAttribute && node.hasAttribute('href')),
    href: node.getAttribute ? String(node.getAttribute('href') || '') : '',
    has_target: !!(node.hasAttribute && node.hasAttribute('target')),
    target: node.getAttribute ? String(node.getAttribute('target') || '') : '',
    hierarchy: pathOf(node)
  }));
  const hrefEntry = entries.find((item) => item.has_href) || null;
  const targetEntry = entries.find((item) => item.has_target) || null;
  return {
    base_count: entries.length,
    has_base_href: !!hrefEntry,
    base_href: hrefEntry ? hrefEntry.href : '',
    has_base_target: !!targetEntry,
    base_target: targetEntry ? targetEntry.target : '',
    document_base_uri: String(document.baseURI || ''),
    location_href: String(window.location.href || ''),
    base_elements: entries
  };
}"""

_DIALOG_STATE_JS = r"""() => {
  const clean = (value, limit) => {
    if (typeof value !== 'string') return '';
    const text = value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
    return text.slice(0, limit || 160);
  };
  const isVisible = (el) => {
    try {
      if (!el || typeof el.getBoundingClientRect !== 'function') return false;
      if (el.hidden) return false;
      const rect = el.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return false;
      const style = window.getComputedStyle(el);
      if (!style) return false;
      return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
    } catch (e) {
      return false;
    }
  };
  const attr = (el, name) => {
    try {
      return el && el.getAttribute ? String(el.getAttribute(name) || '') : '';
    } catch (e) {
      return '';
    }
  };
  const pathOf = (el) => {
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 8) {
      let part = String(cur.tagName || '').toLowerCase();
      const id = cur.getAttribute && cur.getAttribute('id');
      if (id) part += '#' + id;
      const cls = typeof cur.className === 'string' ? cur.className.trim() : '';
      if (cls && cls.split(/\s+/).length) {
        part += '.' + cls.split(/\s+/).slice(0, 3).join('.');
      }
      parts.unshift(part);
      cur = cur.parentElement;
      depth += 1;
    }
    return parts.join(' > ');
  };
  const nameOf = (el) => {
    try {
      const aria = attr(el, 'aria-label').trim();
      if (aria) return clean(aria, 120);
      const text = (typeof el.innerText === 'string' && el.innerText) || el.textContent || '';
      if (text && text.trim()) return clean(text, 120);
      const title = attr(el, 'title').trim();
      if (title) return clean(title, 120);
      const img = el.querySelector && el.querySelector('img[alt]');
      if (img) {
        const alt = clean(attr(img, 'alt'), 120);
        if (alt) return alt;
      }
    } catch (e) {}
    return '';
  };
  const dialog = document.querySelector('dialog#dialog');
  const template = document.getElementById('dialog-template');
  const location_href = String(window.location.href || '');
  let url_ok = false;
  try {
    const parsed = new URL(location_href);
    url_ok = (
      parsed.protocol === 'https:' &&
      parsed.hostname === 'leafletjs.com' &&
      parsed.pathname === '/' &&
      !parsed.search &&
      !parsed.hash
    );
  } catch (e) {
    url_ok = false;
  }
  const result = {
    url: location_href,
    url_ok: url_ok,
    dialog_found: !!dialog,
    dialog_template_present: !!template,
    dialog_visible: false,
    dialog_tag: '',
    dialog_id: '',
    dialog_aria_label: '',
    dialog_text_has_leaflet: false,
    dialog_text_has_ukraine: false,
    dialog_text_excerpt: '',
    controls_count: 0,
    controls: [],
    close_control_count: 0,
    close_controls: []
  };
  if (!dialog) return result;
  let text = '';
  try {
    text = (typeof dialog.innerText === 'string' && dialog.innerText) || dialog.textContent || '';
  } catch (e) {
    text = '';
  }
  result.dialog_visible = isVisible(dialog);
  result.dialog_tag = String(dialog.tagName || '').toLowerCase();
  result.dialog_id = clean(attr(dialog, 'id'), 80);
  result.dialog_aria_label = clean(attr(dialog, 'aria-label'), 120);
  result.dialog_text_has_leaflet = text.indexOf('Leaflet') !== -1;
  result.dialog_text_has_ukraine = text.indexOf('Ukraine') !== -1;
  result.dialog_text_excerpt = clean(text, 300);
  let nodes = [];
  try {
    nodes = Array.from(
      dialog.querySelectorAll('button, a, input, [role="button"], [role="link"]')
    );
  } catch (e) {
    nodes = [];
  }
  const controls = [];
  const closeControls = [];
  for (let i = 0; i < nodes.length && controls.length < 40; i++) {
    const el = nodes[i];
    if (!isVisible(el)) continue;
    let form = null;
    try {
      form = el.form || (el.closest && el.closest('form')) || null;
    } catch (e) {
      form = null;
    }
    const info = {
      tag: String(el.tagName || '').toLowerCase(),
      type: clean(attr(el, 'type'), 40),
      role: clean(attr(el, 'role'), 40),
      id: clean(attr(el, 'id'), 80),
      class_name: clean(
        typeof el.className === 'string' ? el.className : attr(el, 'class'),
        160
      ),
      aria_label: clean(attr(el, 'aria-label'), 120),
      title: clean(attr(el, 'title'), 120),
      name: clean(attr(el, 'name'), 80),
      text: clean(
        (typeof el.innerText === 'string' && el.innerText) || el.textContent || '',
        120
      ),
      href: clean(attr(el, 'href'), 200),
      has_href: !!(el.hasAttribute && el.hasAttribute('href')),
      disabled: !!(
        el.disabled === true ||
        attr(el, 'aria-disabled').trim().toLowerCase() === 'true' ||
        (el.hasAttribute && el.hasAttribute('disabled'))
      ),
      in_form: !!form,
      form_method: form ? clean(attr(form, 'method'), 40) : '',
      accessible_name: nameOf(el),
      hierarchy: pathOf(el)
    };
    controls.push(info);
    if (info.accessible_name === 'Close') closeControls.push(info);
  }
  result.controls_count = controls.length;
  result.controls = controls;
  result.close_control_count = closeControls.length;
  result.close_controls = closeControls;
  return result;
}"""

_MAP_STATE_JS = r"""() => {
  const isVisible = (el) => {
    try {
      if (!el || typeof el.getBoundingClientRect !== 'function') return false;
      const rect = el.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return false;
      const style = window.getComputedStyle(el);
      if (!style) return false;
      return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
    } catch (e) {
      return false;
    }
  };
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/\s+/g, ' ').trim().slice(0, 120);
  };
  const pathOf = (el) => {
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 8) {
      let part = String(cur.tagName || '').toLowerCase();
      const id = cur.getAttribute && cur.getAttribute('id');
      if (id) part += '#' + id;
      const cls = typeof cur.className === 'string' ? cur.className.trim() : '';
      if (cls && cls.split(/\s+/).length) {
        part += '.' + cls.split(/\s+/).slice(0, 3).join('.');
      }
      parts.unshift(part);
      cur = cur.parentElement;
      depth += 1;
    }
    return parts.join(' > ');
  };
  const visibleCount = (selector) => {
    try {
      return Array.from(document.querySelectorAll(selector)).filter(isVisible).length;
    } catch (e) {
      return 0;
    }
  };
  let buttons = [];
  try {
    buttons = Array.from(document.querySelectorAll('.leaflet-control a, .leaflet-control button'));
  } catch (e) {
    buttons = [];
  }
  const mapButtons = [];
  for (let i = 0; i < buttons.length && mapButtons.length < 20; i++) {
    const el = buttons[i];
    if (!isVisible(el)) continue;
    mapButtons.push({
      tag: String(el.tagName || '').toLowerCase(),
      class_name: clean(typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')),
      aria_label: clean(el.getAttribute('aria-label') || ''),
      title: clean(el.getAttribute('title') || ''),
      text: clean(el.innerText || el.textContent || ''),
      href: clean(el.getAttribute('href') || ''),
      hierarchy: pathOf(el)
    });
  }
  let tiles = [];
  try {
    tiles = Array.from(document.querySelectorAll('.leaflet-tile-pane .leaflet-tile'));
  } catch (e) {
    tiles = [];
  }
  let visibleTiles = 0;
  let loadedVisibleTiles = 0;
  for (let i = 0; i < tiles.length; i++) {
    const tile = tiles[i];
    if (!isVisible(tile)) continue;
    visibleTiles += 1;
    if (tile.complete === undefined) {
      loadedVisibleTiles += 1;
    } else if (tile.complete && (tile.naturalWidth === undefined || tile.naturalWidth > 0)) {
      loadedVisibleTiles += 1;
    }
  }
  return {
    zoom_in_visible: visibleCount('.leaflet-control-zoom-in') > 0,
    zoom_out_visible: visibleCount('.leaflet-control-zoom-out') > 0,
    map_button_count: mapButtons.length,
    map_buttons: mapButtons,
    tile_count: tiles.length,
    visible_tile_count: visibleTiles,
    loaded_visible_tile_count: loadedVisibleTiles
  };
}"""


_ZOOM_IN_POINT_JS = r"""() => {
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/\s+/g, ' ').trim().slice(0, 120);
  };
  let target = null;
  const candidates = Array.from(document.querySelectorAll('.leaflet-control-zoom-in'));
  for (const el of candidates) {
    const rect = el.getBoundingClientRect();
    if (rect && rect.width > 0 && rect.height > 0) {
      target = el;
      break;
    }
  }
  if (!target) {
    return { found: false, reason: 'zoom-in control not found' };
  }
  const rect = target.getBoundingClientRect();
  const x = rect.left + rect.width / 2;
  const y = rect.top + rect.height / 2;
  const describe = (el) => {
    if (!el || el.nodeType !== 1) return null;
    let pointerEvents = '';
    try {
      pointerEvents = clean((window.getComputedStyle(el) || {}).pointerEvents || '');
    } catch (e) {
      pointerEvents = '';
    }
    const cls = typeof el.className === 'string'
      ? el.className
      : (el.getAttribute ? (el.getAttribute('class') || '') : '');
    return {
      tag: String(el.tagName || '').toLowerCase(),
      id: el.getAttribute ? clean(el.getAttribute('id') || '') : '',
      class_name: clean(cls),
      pointer_events: pointerEvents
    };
  };
  const hit = document.elementFromPoint(x, y);
  const ancestors = [];
  let cur = hit;
  let depth = 0;
  while (cur && cur.nodeType === 1 && depth < 16) {
    ancestors.push(describe(cur));
    cur = cur.parentElement;
    depth += 1;
  }
  return {
    found: true,
    point: { x: x, y: y },
    viewport: { width: window.innerWidth, height: window.innerHeight },
    target: describe(target),
    target_rect: {
      left: rect.left,
      top: rect.top,
      width: rect.width,
      height: rect.height
    },
    hit: describe(hit),
    hit_is_target: hit === target,
    hit_contains_target: !!(hit && hit.contains && hit.contains(target)),
    ancestors: ancestors
  };
}"""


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


async def _read_tile_srcs(controller: BrowserController) -> list[str]:
    page = controller._current_page()[0]
    srcs = await page.evaluate(_TILE_SRC_JS)
    return [str(src) for src in (srcs or [])]


async def _read_base_diagnostics(controller: BrowserController) -> dict[str, Any] | None:
    """Read-only snapshot of <base href/target> elements on the current page."""
    page = controller._current_page()[0]
    try:
        data = await asyncio.wait_for(page.evaluate(_BASE_DIAGNOSTICS_JS), timeout=1.0)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _read_map_state(controller: BrowserController) -> dict[str, Any] | None:
    """Read-only snapshot of visible map buttons and tiles."""
    page = controller._current_page()[0]
    try:
        data = await asyncio.wait_for(page.evaluate(_MAP_STATE_JS), timeout=1.0)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _read_dialog_state(controller: BrowserController) -> dict[str, Any] | None:
    """Read-only snapshot of the homepage dialog#dialog and its controls."""
    page = controller._current_page()[0]
    try:
        data = await asyncio.wait_for(page.evaluate(_DIALOG_STATE_JS), timeout=2.0)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _wait_dialog_hidden(
    controller: BrowserController, timeout_s: float = DIALOG_HIDE_TIMEOUT_S
) -> tuple[dict[str, Any] | None, float, bool]:
    started = time.perf_counter()
    deadline = started + timeout_s
    state: dict[str, Any] | None = None
    while True:
        state = await _read_dialog_state(controller)
        hidden = isinstance(state, dict) and state.get("dialog_visible") is not True
        if hidden:
            return state, (time.perf_counter() - started) * 1000.0, True
        if time.perf_counter() >= deadline:
            return state, (time.perf_counter() - started) * 1000.0, False
        remaining = max(0.0, deadline - time.perf_counter())
        await asyncio.sleep(min(POLL_INTERVAL_S, remaining))


def _map_ready(state: Any) -> bool:
    if not isinstance(state, dict):
        return False
    try:
        loaded_tiles = int(state.get("loaded_visible_tile_count") or 0)
    except (TypeError, ValueError):
        loaded_tiles = 0
    return (
        state.get("zoom_in_visible") is True
        and state.get("zoom_out_visible") is True
        and loaded_tiles > 0
    )


async def _wait_map_ready(
    controller: BrowserController, timeout_s: float = MAP_READY_TIMEOUT_S
) -> tuple[dict[str, Any] | None, float, bool]:
    started = time.perf_counter()
    deadline = started + timeout_s
    state: dict[str, Any] | None = None
    while True:
        state = await _read_map_state(controller)
        if _map_ready(state):
            return state, (time.perf_counter() - started) * 1000.0, True
        if time.perf_counter() >= deadline:
            return state, (time.perf_counter() - started) * 1000.0, False
        remaining = max(0.0, deadline - time.perf_counter())
        await asyncio.sleep(min(POLL_INTERVAL_S, remaining))


def _extract_zooms(srcs: list[str]) -> list[int]:
    zooms: list[int] = []
    for src in srcs:
        match = ZOOM_PATTERN.search(src or "")
        if match:
            zooms.append(int(match.group(1)))
    return zooms


async def _read_zoom_in_point(controller: BrowserController) -> dict[str, Any] | None:
    """Read-only elementFromPoint diagnostics at the Zoom in control center."""
    page = controller._current_page()[0]
    try:
        data = await asyncio.wait_for(page.evaluate(_ZOOM_IN_POINT_JS), timeout=1.0)
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(data, dict):
        return {"available": False, "error": "unexpected result type"}
    return {"available": True, **data}


async def _save_screenshot(
    controller: BrowserController, path: Path
) -> tuple[bool, str]:
    page = controller._current_page()[0]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.wait_for(page.screenshot(path=str(path)), timeout=10.0)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, str(path)


async def _run(homepage: bool = False, inspect_only: bool = False) -> int:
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

    ok = True
    with tempfile.TemporaryDirectory(prefix="tkydive-map-probe-") as tmp_home:
        cfg.persistence.home = tmp_home
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        controller = BrowserController(cfg.tkydive.browser, manager)
        try:
            target_url = HOMEPAGE_URL if homepage else PAGE_URL
            print("target:", target_url)
            open_result = await _handle(
                controller, {"action": "open", "url": target_url}
            )
            print("open:", _summarize(open_result))
            if not _result_ok(open_result):
                ok = False
                return 2

            wait_result = await _handle(
                controller,
                {"action": "wait_text", "text": "Leaflet", "timeout_s": 10.0},
            )
            print("wait_text Leaflet:", _summarize(wait_result))
            if not _result_ok(wait_result):
                ok = False
                return 2

            inspect_result = await _handle(controller, {"action": "inspect"})
            print("inspect:", _summarize(inspect_result, limit=2000))
            if not _result_ok(inspect_result):
                ok = False
                return 2

            base_diagnostics = await _read_base_diagnostics(controller)
            print(
                "base diagnostics:",
                _summarize({"available": base_diagnostics is not None, **(base_diagnostics or {})}, limit=1600),
            )

            if homepage and not inspect_only:
                dialog_state = await _read_dialog_state(controller)
                print(
                    "dialog state:",
                    _summarize(
                        {"available": dialog_state is not None, **(dialog_state or {})},
                        limit=5000,
                    ),
                )
                reasons: list[str] = []
                if not isinstance(dialog_state, dict):
                    reasons.append("dialog state unavailable")
                else:
                    if dialog_state.get("url_ok") is not True:
                        reasons.append("page is not https://leafletjs.com/")
                    if dialog_state.get("dialog_found") is not True:
                        reasons.append("dialog#dialog not found")
                    if dialog_state.get("dialog_visible") is not True:
                        reasons.append("dialog#dialog is not visible")
                    if dialog_state.get("dialog_text_has_leaflet") is not True:
                        reasons.append("dialog text does not contain Leaflet")
                    if dialog_state.get("dialog_text_has_ukraine") is not True:
                        reasons.append("dialog text does not contain Ukraine")
                    close_controls = dialog_state.get("close_controls") or []
                    if (
                        dialog_state.get("close_control_count") != 1
                        or not isinstance(close_controls, list)
                        or len(close_controls) != 1
                        or close_controls[0].get("tag") != "button"
                    ):
                        reasons.append("visible Close button is not uniquely confirmed")
                if reasons:
                    ok = False
                    print(
                        "close failure controls:",
                        _summarize(
                            {
                                "reasons": reasons,
                                "dialog": {
                                    key: (dialog_state or {}).get(key)
                                    for key in (
                                        "url",
                                        "url_ok",
                                        "dialog_found",
                                        "dialog_visible",
                                        "dialog_text_has_leaflet",
                                        "dialog_text_has_ukraine",
                                        "close_control_count",
                                    )
                                }
                                if isinstance(dialog_state, dict)
                                else None,
                                "close_controls": (
                                    dialog_state.get("close_controls")
                                    if isinstance(dialog_state, dict)
                                    else None
                                ),
                                "controls": (
                                    dialog_state.get("controls")
                                    if isinstance(dialog_state, dict)
                                    else None
                                ),
                            },
                            limit=5000,
                        ),
                    )
                    print("RESULT:", "FAIL", "; ".join(reasons))
                    return 2

                close_result = await _handle(
                    controller, {"action": "click", "name": "Close"}
                )
                print("click Close:", _summarize(close_result, limit=1500))
                if not _result_ok(close_result):
                    ok = False
                    failure_state = await _read_dialog_state(controller)
                    print(
                        "close failure controls:",
                        _summarize(
                            {
                                "click_result": close_result,
                                "dialog_visible": (
                                    failure_state.get("dialog_visible")
                                    if isinstance(failure_state, dict)
                                    else None
                                ),
                                "close_controls": (
                                    failure_state.get("close_controls")
                                    if isinstance(failure_state, dict)
                                    else None
                                ),
                                "controls": (
                                    failure_state.get("controls")
                                    if isinstance(failure_state, dict)
                                    else None
                                ),
                            },
                            limit=5000,
                        ),
                    )
                    print("RESULT:", "FAIL", "dialog#dialog Close click did not succeed")
                    return 2

                hidden_state, hidden_wait_ms, hidden = await _wait_dialog_hidden(controller)
                print(
                    "dialog hidden wait:",
                    _summarize(
                        {
                            "hidden": hidden,
                            "elapsed_ms": round(hidden_wait_ms, 1),
                            "dialog_found": (
                                hidden_state.get("dialog_found")
                                if isinstance(hidden_state, dict)
                                else None
                            ),
                            "dialog_visible": (
                                hidden_state.get("dialog_visible")
                                if isinstance(hidden_state, dict)
                                else None
                            ),
                        },
                        limit=1500,
                    ),
                )
                if not hidden:
                    ok = False
                    print(
                        "close failure controls:",
                        _summarize(
                            {
                                "close_controls": (
                                    hidden_state.get("close_controls")
                                    if isinstance(hidden_state, dict)
                                    else None
                                ),
                                "controls": (
                                    hidden_state.get("controls")
                                    if isinstance(hidden_state, dict)
                                    else None
                                ),
                            },
                            limit=5000,
                        ),
                    )
                    print("RESULT:", "FAIL", "dialog#dialog did not hide after Close click")
                    return 2

            map_state, map_wait_ms, map_ready = await _wait_map_ready(controller)
            print(
                "map wait:",
                _summarize(
                    {
                        "ready": map_ready,
                        "elapsed_ms": round(map_wait_ms, 1),
                        "state": map_state,
                    },
                    limit=2400,
                ),
            )
            if not map_ready:
                ok = False
                print(
                    "RESULT:",
                    "FAIL",
                    "map buttons/tiles were not visible before click",
                )
                return 2

            if inspect_only:
                point_info = await _read_zoom_in_point(controller)
                print(
                    "zoom-in elementFromPoint:",
                    _summarize(point_info, limit=3000),
                )
                screenshot_path = PROJECT_ROOT / ".screenshots" / "leaflet_home.png"
                saved, detail = await _save_screenshot(controller, screenshot_path)
                print(
                    "screenshot:",
                    _summarize(
                        {"saved": saved, "path": str(screenshot_path), "detail": detail}
                    ),
                )
                if not saved:
                    ok = False
                print(
                    "RESULT:",
                    "PASS" if ok else "FAIL",
                    "inspect-only; no click performed",
                )
                return 0 if ok else 1

            before_srcs = await _read_tile_srcs(controller)
            before_zooms = _extract_zooms(before_srcs)
            print(
                "before click:",
                _summarize(
                    {
                        "tile_count": len(before_srcs),
                        "zoom_levels": sorted(set(before_zooms)),
                        "z_values": before_zooms,
                    }
                ),
            )

            click_started = time.perf_counter()
            click_result = await _handle(
                controller, {"action": "click", "name": "Zoom in"}
            )
            click_returned = time.perf_counter()
            click_elapsed_ms = (click_returned - click_started) * 1000.0
            print(
                "click Zoom in:",
                _summarize(click_result),
                f"(handler {click_elapsed_ms:.1f} ms)",
            )
            if not _result_ok(click_result):
                ok = False
                return 2

            before_set = set(before_zooms)
            changed = False
            wait_elapsed_ms = 0.0
            after_srcs = before_srcs
            after_zooms = before_zooms
            deadline = click_returned + WAIT_CHANGE_LIMIT_S
            while True:
                after_srcs = await _read_tile_srcs(controller)
                after_zooms = _extract_zooms(after_srcs)
                wait_elapsed_ms = (time.perf_counter() - click_returned) * 1000.0
                if set(after_zooms) != before_set:
                    changed = True
                    break
                if time.perf_counter() >= deadline:
                    break
                remaining = max(0.0, deadline - time.perf_counter())
                await asyncio.sleep(min(POLL_INTERVAL_S, remaining))

            print(
                "after click:",
                _summarize(
                    {
                        "tile_count": len(after_srcs),
                        "zoom_levels": sorted(set(after_zooms)),
                        "z_values": after_zooms,
                    }
                ),
            )
            print(
                "verification:",
                _summarize(
                    {
                        "zoom_changed": changed,
                        "before_zoom_levels": sorted(set(before_zooms)),
                        "after_zoom_levels": sorted(set(after_zooms)),
                        "before_tile_count": len(before_srcs),
                        "after_tile_count": len(after_srcs),
                        "click_handler_ms": round(click_elapsed_ms, 1),
                        "wait_after_click_ms": round(wait_elapsed_ms, 1),
                        "total_ms": round(
                            (click_started and (time.perf_counter() - click_started) * 1000.0),
                            1,
                        ),
                    }
                ),
            )
            if not changed or not after_zooms:
                ok = False
            print(
                "RESULT:",
                "PASS" if ok else "FAIL",
                "zoom tiles changed from",
                sorted(set(before_zooms)),
                "to",
                sorted(set(after_zooms)),
            )
            return 0 if ok else 1
        finally:
            await controller.shutdown()
            await manager.shutdown()
            print("cleanup: controller.shutdown() + manager.shutdown()")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Leaflet map probe; the only interaction is a single "
            "controller.handle click on Zoom in."
        )
    )
    parser.add_argument(
        "--homepage",
        action="store_true",
        help="probe https://leafletjs.com/ instead of the quick-start example map",
    )
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help=(
            "read elementFromPoint at Zoom in center and save a screenshot "
            "of the public page, then exit without clicking"
        ),
    )
    return parser.parse_args(argv)


def main() -> int:
    args = _parse_args()
    try:
        return asyncio.run(_run(homepage=args.homepage, inspect_only=args.inspect_only))
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
