"""Standalone diagnostic probe for the anonymous XMind sample diagram.

The script calls the real ``BrowserController.handle`` for the public
mind-map-maker page and its embedded editor frame (including the new
``frame_url`` and ``diagram_add_child`` arguments). It checks the exact main
page and child frame origin/path, the anonymous four-branch sample and
``inspect(frame_url)`` ``svg_texts`` before calling ``diagram_add_child`` once
(no retry). On success it reuses the same dedicated temporary headless Edge
page to verify ``Main Topic 5``, Ctrl+z, Control+Shift+z and a canvas
screenshot.

It never signs in, saves, exports, shares, uses AI features, calls private
XMind APIs, mutates the DOM from page scripts, or reads/touches the daily
browser profile or config. The only files it writes are
``.screenshots/xmind_added.png`` after ``Main Topic 5`` first appears and
before undo, ``.screenshots/xmind_redo.png`` after all checks pass and, only
in the ``diagram_add_child`` failure diagnostics branch,
``.screenshots/xmind_unverified.png``.

Run from the repository root:

    .venv/Scripts/python.exe scripts/tkydive_xmind_probe.py

Pass ``--inspect-only`` to print read-only hit-test diagnostics for the
``Central Topic`` node and exit before ``diagram_add_child`` (all interaction
is disabled in this mode).

Pass ``--toolbar-test`` to reuse the anonymous four-branch checks and the
read-only ``Central Topic`` center hit-test diagnostics, then skip
``diagram_add_child`` and Tab entirely: click the ``Central Topic`` center
once with ``page.mouse.click``, click the nearest event-receiving parent
``div`` of the unique visible ``Subtopic`` text once (non-force,
timeout=3000), verify ``Main Topic 5`` appears, and reuse the original
Ctrl+z/Control+Shift+z and canvas screenshot checks. This mode never repeats a write
and never signs in, saves, exports or shares.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tkydive.browser import BrowserController, sanitize_url  # noqa: E402
from tkydive.desktop import FakeDesktop  # noqa: E402
from tkydive.manager import TaskManager  # noqa: E402
from universal_computer.config import AppConfig  # noqa: E402

PAGE_URL = "https://xmind.com/tools/mind-map-maker"
FRAME_URL = "https://app.xmind.com/xmind-embed-editor"
NODE_SELECTOR = "svg foreignObject[data-view-type=text]"
CENTRAL_TOPIC = "Central Topic"
BRANCH_TOPICS = ("Main Topic 1", "Main Topic 2", "Main Topic 3", "Main Topic 4")
NEW_TOPIC = "Main Topic 5"
SCREENSHOT_PATH = PROJECT_ROOT / ".screenshots" / "xmind_redo.png"

# Read-only snapshot script: fonts status plus node text/geometry/computed font.
# It never changes the DOM, XMind state or application storage.
_CANVAS_SNAPSHOT_JS = r"""() => {
  const clean = (value) =>
    String(value || '').replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
  const nodes = Array.from(
    document.querySelectorAll('svg foreignObject[data-view-type=text]')
  );
  const items = nodes.map((el) => {
    const rect = el.getBoundingClientRect();
    const textEl = el.firstElementChild || el;
    const cs = window.getComputedStyle(textEl);
    return {
      text: clean(el.innerText || el.textContent || ''),
      rect: [
        Math.round(rect.left),
        Math.round(rect.top),
        Math.round(rect.width),
        Math.round(rect.height)
      ],
      font: [cs.fontFamily, cs.fontSize, cs.fontWeight, cs.fontStyle].join('|')
    };
  });
  let fontsStatus = 'unsupported';
  let loadedFonts = 0;
  try {
    fontsStatus = document.fonts ? document.fonts.status : 'unsupported';
  } catch (e) {
    fontsStatus = 'error';
  }
  try {
    if (document.fonts) {
      for (const face of document.fonts) {
        if (face && face.status === 'loaded') loadedFonts += 1;
      }
    }
  } catch (e) {}
  return {fontsStatus: fontsStatus, loadedFonts: loadedFonts, items: items};
}"""

# Read-only main-page hit test at a main-frame viewport point.
_MAIN_POINT_HIT_JS = r"""([x, y]) => {
  const el = document.elementFromPoint(x, y);
  if (!el) return null;
  let cls = '';
  try {
    cls = typeof el.className === 'string'
      ? el.className
      : (el.getAttribute ? (el.getAttribute('class') || '') : '');
  } catch (e) {}
  return {tag: String(el.tagName || '').toLowerCase(), class: cls};
}"""

# Read-only in-frame hit test for the target foreignObject: locates the node
# by exact text, hit-tests its rect center, and reports descriptors only.
_FRAME_TARGET_INDEX_JS = r"""(targetText) => {
  const clean = (value) =>
    String(value || '').replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
  const nodes = Array.from(
    document.querySelectorAll('svg foreignObject[data-view-type=text]')
  );
  const matches = nodes
    .map((el, index) => ({el: el, index: index}))
    .filter((item) =>
      clean(item.el.innerText || item.el.textContent || '') === targetText
    );
  return {
    count: matches.length,
    index: matches.length ? matches[0].index : -1
  };
}"""

_FRAME_POINT_HIT_JS = r"""(targetText) => {
  const clean = (value) =>
    String(value || '').replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
  const describe = (el) => {
    if (!el) return null;
    let cls = '';
    try {
      cls = typeof el.className === 'string'
        ? el.className
        : (el.getAttribute ? (el.getAttribute('class') || '') : '');
    } catch (e) {}
    let pointerEvents = '';
    try {
      pointerEvents = window.getComputedStyle(el).pointerEvents || '';
    } catch (e) {}
    return {
      tag: String(el.tagName || '').toLowerCase(),
      class: cls,
      role: el.getAttribute ? (el.getAttribute('role') || '') : '',
      pointerEvents: pointerEvents
    };
  };
  const target = Array.from(
    document.querySelectorAll('svg foreignObject[data-view-type=text]')
  ).find((el) => clean(el.innerText || el.textContent || '') === targetText);
  if (!target) return {found: false};
  const rect = target.getBoundingClientRect();
  const center = {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
  const hit = document.elementFromPoint(center.x, center.y);
  const targetAncestors = new Set();
  for (let cur = target; cur; cur = cur.parentElement) {
    targetAncestors.add(cur);
  }
  let lca = hit;
  while (lca && !targetAncestors.has(lca)) {
    lca = lca.parentElement;
  }
  const hitAncestors = [];
  for (let cur = hit; cur && hitAncestors.length < 40; cur = cur.parentElement) {
    hitAncestors.push(describe(cur));
  }
  return {
    found: true,
    target: describe(target),
    target_rect: {
      left: rect.left,
      top: rect.top,
      width: rect.width,
      height: rect.height
    },
    target_center: center,
    hit: describe(hit),
    hit_is_target: hit === target,
    hit_contains_target: Boolean(hit && hit.contains(target)),
    target_contains_hit: Boolean(hit && target.contains(hit)),
    hit_ancestors: hitAncestors,
    nearest_common_ancestor: describe(lca)
  };
}"""

# Read-only: walk up from the exact Subtopic text node and return its nearest
# visible ancestor div that can receive pointer events (pointer-events not
# none). Returns the element itself so the caller can click it once.
_NEAREST_EVENT_PARENT_DIV_JS = r"""(el) => {
  let cur = el ? el.parentElement : null;
  while (cur) {
    if (String(cur.tagName || '').toLowerCase() === 'div') {
      let cs = null;
      try {
        cs = window.getComputedStyle(cur);
      } catch (e) {}
      let rect = null;
      try {
        rect = cur.getBoundingClientRect();
      } catch (e) {}
      const visible = Boolean(rect) && rect.width > 0 && rect.height > 0 &&
        Boolean(cs) && cs.display !== 'none' &&
        cs.visibility !== 'hidden' && cs.opacity !== '0';
      const receivesEvents = Boolean(cs) && cs.pointerEvents !== 'none';
      if (visible && receivesEvents) {
        return cur;
      }
    }
    cur = cur.parentElement;
  }
  return null;
}"""

# Read-only descriptor for the Subtopic parent div chosen above.
_DESCRIBE_ELEMENT_JS = r"""(el) => {
  if (!el) return null;
  let cls = '';
  try {
    cls = typeof el.className === 'string'
      ? el.className
      : (el.getAttribute ? (el.getAttribute('class') || '') : '');
  } catch (e) {}
  let pointerEvents = '';
  let display = '';
  let visibility = '';
  let opacity = '';
  try {
    const cs = window.getComputedStyle(el);
    pointerEvents = cs.pointerEvents || '';
    display = cs.display || '';
    visibility = cs.visibility || '';
    opacity = cs.opacity || '';
  } catch (e) {}
  const rect = el.getBoundingClientRect();
  return {
    tag: String(el.tagName || '').toLowerCase(),
    class: cls,
    role: el.getAttribute ? (el.getAttribute('role') || '') : '',
    pointerEvents: pointerEvents,
    display: display,
    visibility: visibility,
    opacity: opacity,
    rect: [
      Math.round(rect.left),
      Math.round(rect.top),
      Math.round(rect.width),
      Math.round(rect.height)
    ]
  };
}"""


# Read-only diagnostics used only after diagram_add_child fails: reports
# activeElement descriptors (never text/value content), enclosing
# .sheet-viewer.active membership, blank flag and visible Subtopic toolbar
# element descriptors. It never mutates the DOM or reads input values.
_ACTIVE_ELEMENT_DIAG_JS = r"""() => {
  const clean = (value) =>
    String(value || '').replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
  const classesOf = (el) => {
    if (!el) return '';
    try {
      return typeof el.className === 'string'
        ? el.className
        : (el.getAttribute ? (el.getAttribute('class') || '') : '');
    } catch (e) {
      return '';
    }
  };
  const active = document.activeElement || null;
  let activeInfo = null;
  if (active) {
    const rect = active.getBoundingClientRect();
    let opacity = '';
    let pointerEvents = '';
    try {
      const cs = window.getComputedStyle(active);
      opacity = cs.opacity || '';
      pointerEvents = cs.pointerEvents || '';
    } catch (e) {}
    let inSheetViewerActive = false;
    try {
      inSheetViewerActive = Boolean(
        active.closest && active.closest('.sheet-viewer.active')
      );
    } catch (e) {}
    let blank = false;
    try {
      blank = clean(active.textContent || '') === '';
    } catch (e) {}
    let contenteditableAttrExists = false;
    let classAttrExists = false;
    try {
      if (active.getAttribute) {
        contenteditableAttrExists =
          active.getAttribute('contenteditable') !== null;
        classAttrExists = active.getAttribute('class') !== null;
      }
    } catch (e) {}
    const childElements = [];
    try {
      const children = active.children ? Array.from(active.children) : [];
      for (const child of children.slice(0, 20)) {
        const attrNames = [];
        try {
          if (child.attributes) {
            for (const attr of Array.from(child.attributes)) {
              attrNames.push(String(attr.name || ''));
            }
          }
        } catch (e) {}
        childElements.push({
          tag: String(child.tagName || '').toLowerCase(),
          attr_names: attrNames
        });
      }
    } catch (e) {}
    activeInfo = {
      tag: String(active.tagName || '').toLowerCase(),
      class: classesOf(active),
      contenteditable: active.getAttribute
        ? active.getAttribute('contenteditable')
        : null,
      contenteditable_attr_exists: contenteditableAttrExists,
      class_attr_exists: classAttrExists,
      child_elements: childElements,
      opacity: opacity,
      pointerEvents: pointerEvents,
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      in_sheet_viewer_active: inSheetViewerActive,
      blank: blank
    };
  }
  const visibleSubtopic = [];
  const elements = Array.from(document.querySelectorAll('*'));
  for (const el of elements) {
    if (visibleSubtopic.length >= 20) break;
    let text = '';
    try {
      text = clean(el.textContent || '');
    } catch (e) {
      continue;
    }
    if (text !== 'Subtopic') continue;
    let visible = false;
    try {
      const rect = el.getBoundingClientRect();
      const cs = window.getComputedStyle(el);
      visible = rect.width > 0 && rect.height > 0 &&
        cs.display !== 'none' && cs.visibility !== 'hidden' &&
        cs.opacity !== '0';
    } catch (e) {
      visible = false;
    }
    if (!visible) continue;
    visibleSubtopic.push({
      tag: String(el.tagName || '').toLowerCase(),
      class: classesOf(el)
    });
  }
  return {
    activeElement: activeInfo,
    visible_subtopic_toolbar_elements: visibleSubtopic
  };
}"""


def _print_call(
    label: str,
    arguments: dict[str, Any],
    wall_ms: float,
    result: dict[str, Any],
) -> None:
    keys = sorted(result.keys())
    print(f"\n=== {label} ===")
    print("request: " + json.dumps(arguments, ensure_ascii=False))
    print(f"wall_elapsed_ms: {wall_ms:.1f}")
    print("returned_fields: " + (", ".join(keys) if keys else "<none>"))
    print(f"payload_elapsed_ms: {result.get('elapsed_ms', '<missing>')}")
    print("result:")
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


async def _call(
    controller: BrowserController,
    label: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    result = await controller.handle(arguments)
    wall_ms = (time.perf_counter() - started) * 1000.0
    if not isinstance(result, dict):
        result = {
            "ok": False,
            "error": {
                "type": "InvalidResult",
                "message": f"unexpected return type {type(result).__name__}",
            },
        }
    _print_call(label, arguments, wall_ms, result)
    return result


def _origin_path(url: str) -> tuple[str, str, int | None, str] | None:
    try:
        parsed = urlsplit(url or "")
        port = parsed.port
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    return (
        parsed.scheme.lower(),
        parsed.hostname.lower(),
        port,
        parsed.path.rstrip("/"),
    )


def _exact_origin_path(actual_url: str, target_url: str) -> bool:
    actual = _origin_path(actual_url)
    target = _origin_path(target_url)
    return actual is not None and target is not None and actual == target


async def _wait_for_editor_frame(page: Any, timeout_s: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout_s
    while True:
        frames = [frame for frame in page.frames if not frame.is_detached()]
        for frame in frames:
            if _exact_origin_path(frame.url, FRAME_URL):
                return frame
        if time.monotonic() >= deadline:
            seen = sorted({sanitize_url(frame.url) or "<empty>" for frame in frames})
            raise RuntimeError(
                f"editor frame {FRAME_URL!r} not found within {timeout_s:.1f}s; "
                f"frames={seen}"
            )
        await asyncio.sleep(0.2)


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").replace("\u200b", "").split())


async def _exact_visible_nodes(frame: Any, text: str) -> list[Any]:
    locator = frame.locator(NODE_SELECTOR)
    try:
        count = await locator.count()
    except Exception:  # noqa: BLE001 - frame may still be loading
        return []
    matches: list[Any] = []
    for index in range(min(count, 300)):
        node = locator.nth(index)
        try:
            if not await node.is_visible():
                continue
            raw = await node.text_content(timeout=1500) or ""
        except Exception:  # noqa: BLE001 - transient node/frame state
            continue
        if _normalize_text(raw) == text:
            matches.append(node)
    return matches


async def _has_exact_visible_node(frame: Any, text: str) -> bool:
    return bool(await _exact_visible_nodes(frame, text))


async def _wait_exact_presence(
    frame: Any,
    text: str,
    *,
    present: bool,
    timeout_s: float = 10.0,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        exists = await _has_exact_visible_node(frame, text)
        if exists == present:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.15)


async def _wait_canvas_stable(
    frame: Any,
    *,
    timeout_s: float = 15.0,
    hold_s: float = 0.6,
    interval_s: float = 0.2,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    previous_key: str | None = None
    stable_since: float | None = None
    last_snapshot: dict[str, Any] | None = None
    last_error = ""

    while time.monotonic() < deadline:
        try:
            snapshot = await asyncio.wait_for(
                frame.evaluate(_CANVAS_SNAPSHOT_JS), timeout=2.0
            )
        except Exception as exc:  # noqa: BLE001 - frame may be navigating
            last_error = type(exc).__name__
            previous_key = None
            stable_since = None
            await asyncio.sleep(interval_s)
            continue

        if not isinstance(snapshot, dict):
            last_error = "snapshot was not an object"
            previous_key = None
            stable_since = None
            await asyncio.sleep(interval_s)
            continue

        last_snapshot = snapshot
        items = snapshot.get("items")
        fonts_status = snapshot.get("fontsStatus")
        fonts_ready = fonts_status in ("loaded", "unsupported")
        if fonts_ready and isinstance(items, list) and items:
            key = json.dumps(snapshot, sort_keys=True, ensure_ascii=False)
            now = time.monotonic()
            if key == previous_key:
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= hold_s:
                    return snapshot
            else:
                previous_key = key
                stable_since = now
        else:
            previous_key = None
            stable_since = None

        await asyncio.sleep(interval_s)

    summary = "no snapshot"
    if last_snapshot is not None:
        summary = (
            f"fontsStatus={last_snapshot.get('fontsStatus')} "
            f"node_count={len(last_snapshot.get('items') or [])}"
        )
    if last_error:
        summary += f" last_error={last_error}"
    raise RuntimeError(
        f"canvas fonts/nodes did not stabilize within {timeout_s:.1f}s ({summary})"
    )


async def _screenshot_canvas(frame: Any, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    svgs = frame.locator("svg:has(foreignObject[data-view-type=text])")
    count = await svgs.count()
    best = None
    best_area = -1.0
    for index in range(min(count, 30)):
        candidate = svgs.nth(index)
        if not await candidate.is_visible():
            continue
        box = await candidate.bounding_box()
        if not box or box["width"] <= 1 or box["height"] <= 1:
            continue
        area = float(box["width"]) * float(box["height"])
        if area > best_area:
            best_area = area
            best = candidate
    if best is None:
        raise RuntimeError("canvas svg not found for screenshot")
    await best.screenshot(path=str(path), timeout=15000)
    return "svg_canvas"


async def _pre_add_child_diagnostics(page: Any, frame: Any) -> tuple[float, float]:
    """Read-only hit-test diagnostics for Central Topic before any write."""
    target_state = await frame.evaluate(_FRAME_TARGET_INDEX_JS, CENTRAL_TOPIC)
    match_count = (
        int(target_state.get("count", 0))
        if isinstance(target_state, dict)
        else 0
    )
    if match_count <= 0:
        raise RuntimeError(
            f"{CENTRAL_TOPIC!r} not found for pre-add-child diagnostics"
        )
    node = frame.locator(NODE_SELECTOR).nth(int(target_state["index"]))
    await node.scroll_into_view_if_needed(timeout=5000)
    box = await node.bounding_box()
    if not box:
        raise RuntimeError(
            f"{CENTRAL_TOPIC!r} bounding box unavailable after scroll_into_view"
        )
    box_payload = {
        "x": float(box["x"]),
        "y": float(box["y"]),
        "width": float(box["width"]),
        "height": float(box["height"]),
    }
    center_x = box_payload["x"] + box_payload["width"] / 2.0
    center_y = box_payload["y"] + box_payload["height"] / 2.0
    main_hit = await page.evaluate(_MAIN_POINT_HIT_JS, [center_x, center_y])
    frame_hit = await frame.evaluate(_FRAME_POINT_HIT_JS, CENTRAL_TOPIC)
    if not isinstance(frame_hit, dict) or frame_hit.get("found") is not True:
        raise RuntimeError(
            f"{CENTRAL_TOPIC!r} not found for in-frame elementFromPoint"
        )
    print("\n=== pre-diagram_add_child read-only diagnostics ===")
    print(f"central_topic_matches: {match_count}")
    print(
        "bounding_box_main_viewport: "
        + json.dumps(box_payload, ensure_ascii=False)
    )
    print(
        "bounding_box_center_main_viewport: "
        f"x={center_x:.2f} y={center_y:.2f}"
    )
    print(
        "main_page_element_from_point: "
        + json.dumps(main_hit, ensure_ascii=False)
    )
    print("frame_element_from_point:")
    print(json.dumps(frame_hit, ensure_ascii=False, indent=2))
    return center_x, center_y


async def _find_unique_visible_subtopic(frame: Any, timeout_s: float = 10.0) -> Any:
    """Locate the single visible exact ``Subtopic`` text in the frame."""
    deadline = time.monotonic() + timeout_s
    last_total = 0
    last_visible = 0
    while True:
        locator = frame.get_by_text("Subtopic", exact=True)
        try:
            total = await locator.count()
        except Exception:  # noqa: BLE001 - frame may still be settling
            total = 0
        visible: list[Any] = []
        for index in range(min(total, 50)):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible():
                    visible.append(candidate)
            except Exception:  # noqa: BLE001 - transient frame state
                continue
        last_total = total
        last_visible = len(visible)
        if last_total >= 1 and last_visible == 1:
            return visible[0]
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "expected exactly one visible 'Subtopic' text; "
                f"matches={last_total} visible={last_visible}"
            )
        await asyncio.sleep(0.15)


async def _toolbar_test_click(page: Any, frame: Any, center: tuple[float, float]) -> None:
    """Single-click Central Topic then its visible Subtopic toolbar item once."""
    center_x, center_y = center
    print(
        "\n=== toolbar_test: click Central Topic center via page.mouse.click ==="
    )
    print(f"mouse_click: x={center_x:.2f} y={center_y:.2f} clicks=1")
    await page.mouse.click(center_x, center_y)

    started = time.perf_counter()
    subtopic = await _find_unique_visible_subtopic(frame)
    print(
        "subtopic_unique_visible: True "
        f"elapsed_ms={(time.perf_counter() - started) * 1000.0:.1f}"
    )

    handle = await subtopic.evaluate_handle(_NEAREST_EVENT_PARENT_DIV_JS)
    parent_element = handle.as_element()
    if parent_element is None:
        raise RuntimeError(
            "no visible event-receiving parent div found for 'Subtopic'"
        )
    descriptor = await parent_element.evaluate(_DESCRIBE_ELEMENT_JS)
    print(
        "subtopic_parent_div: "
        + json.dumps(descriptor, ensure_ascii=False, default=str)
    )
    print("subtopic_parent_div_click: non_force=True timeout_ms=3000 clicks=1")
    await parent_element.click(timeout=3000)
    print("subtopic_parent_div_clicked: True")


async def _verify_new_topic_undo_redo_screenshot(
    page: Any,
    frame: Any,
    *,
    appeared_label: str,
    source: str,
) -> None:
    """Verify Main Topic 5 appeared, then reuse Ctrl+z/Control+Shift+z and screenshot."""
    started = time.perf_counter()
    appeared = await _wait_exact_presence(
        frame, NEW_TOPIC, present=True, timeout_s=10.0
    )
    print(
        f"{appeared_label}: {NEW_TOPIC!r} visible={appeared} "
        f"elapsed_ms={(time.perf_counter() - started) * 1000.0:.1f}"
    )
    if not appeared:
        raise RuntimeError(f"{NEW_TOPIC!r} did not appear after {source}")

    await page.screenshot(path=".screenshots/xmind_added.png")

    started = time.perf_counter()
    await page.keyboard.press("Control+z")
    disappeared = await _wait_exact_presence(
        frame, NEW_TOPIC, present=False, timeout_s=10.0
    )
    print(
        f"after_ctrl_z: {NEW_TOPIC!r} visible={not disappeared} "
        f"disappeared={disappeared} "
        f"elapsed_ms={(time.perf_counter() - started) * 1000.0:.1f}"
    )
    if not disappeared:
        raise RuntimeError(f"{NEW_TOPIC!r} did not disappear after Ctrl+z")

    started = time.perf_counter()
    await page.keyboard.press("Control+Shift+z")
    restored = await _wait_exact_presence(
        frame, NEW_TOPIC, present=True, timeout_s=10.0
    )
    print(
        f"after_ctrl_shift_z: {NEW_TOPIC!r} visible={restored} "
        f"elapsed_ms={(time.perf_counter() - started) * 1000.0:.1f}"
    )
    if not restored:
        raise RuntimeError(
            f"{NEW_TOPIC!r} did not reappear after Control+Shift+z"
        )

    await _wait_canvas_stable(frame, timeout_s=10.0)
    method = await _screenshot_canvas(frame, SCREENSHOT_PATH)
    size = SCREENSHOT_PATH.stat().st_size if SCREENSHOT_PATH.is_file() else 0
    print(
        f"canvas_screenshot: path={SCREENSHOT_PATH} method={method} bytes={size}"
    )


async def _print_failure_diagnostics(frame: Any, *, interval_s: float = 0.5) -> None:
    """Two read-only snapshots around a diagram_add_child failure."""
    print("\n=== diagram_add_child failed: read-only diagnostics ===")
    for attempt in (1, 2):
        try:
            payload = await asyncio.wait_for(
                frame.evaluate(_ACTIVE_ELEMENT_DIAG_JS), timeout=5.0
            )
            print(f"sample_{attempt}:")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        except Exception as exc:  # noqa: BLE001 - diagnostics must not mask failure
            print(
                f"sample_{attempt}_error: {type(exc).__name__}: {str(exc)[:200]}"
            )
        if attempt == 1:
            await asyncio.sleep(interval_s)


async def _run_canvas_probe(
    page: Any,
    controller: BrowserController,
    *,
    inspect_only: bool = False,
    toolbar_test: bool = False,
    settle_test: bool = False,
) -> None:
    if not _exact_origin_path(page.url, PAGE_URL):
        raise RuntimeError(
            f"main page URL mismatch: {sanitize_url(page.url) or '<unknown>'}"
        )
    frame = await _wait_for_editor_frame(page)
    print("main_page_exact_origin_path: True")
    print(f"editor_frame_url: {sanitize_url(frame.url) or '<unknown>'}")

    stability = await _wait_canvas_stable(frame)
    items = stability.get("items") or []
    texts = [item.get("text") for item in items if isinstance(item, dict)]
    print(
        "canvas_stable: "
        f"fontsStatus={stability.get('fontsStatus')} "
        f"loadedFonts={stability.get('loadedFonts')} "
        f"node_count={len(items)} "
        f"texts={json.dumps(texts, ensure_ascii=False)}"
    )
    missing = [
        topic for topic in (CENTRAL_TOPIC, *BRANCH_TOPICS) if topic not in texts
    ]
    if missing:
        raise RuntimeError(f"anonymous sample missing nodes: {missing}")
    if NEW_TOPIC in texts:
        raise RuntimeError(
            f"{NEW_TOPIC!r} already exists before diagram_add_child"
        )
    print(f"anonymous_sample_4_branches: {list(BRANCH_TOPICS)}")

    center = await _pre_add_child_diagnostics(page, frame)
    if inspect_only:
        print(
            "inspect_only: diagnostics complete; skipping diagram_add_child "
            "and all click/write actions"
        )
        return
    if toolbar_test:
        await _toolbar_test_click(page, frame, center)
        await _verify_new_topic_undo_redo_screenshot(
            page,
            frame,
            appeared_label="after_toolbar_click",
            source="toolbar Subtopic click",
        )
        return

    if settle_test:
        print(
            "\n=== settle_test: extra asyncio.sleep(6) before diagram_add_child ==="
        )
        await asyncio.sleep(6)

    add_result = await _call(
        controller,
        "diagram_add_child",
        {
            "action": "diagram_add_child",
            "frame_url": FRAME_URL,
            "name": CENTRAL_TOPIC,
        },
    )
    if add_result.get("ok") is not True:
        await _print_failure_diagnostics(frame)
        try:
            await page.screenshot(path=".screenshots/xmind_unverified.png")
            print(
                "failure_screenshot: path=.screenshots/xmind_unverified.png"
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must not mask failure
            print(
                "failure_screenshot_error: "
                f"{type(exc).__name__}: {str(exc)[:200]}"
            )
        raise RuntimeError("diagram_add_child failed; no retry")

    await _verify_new_topic_undo_redo_screenshot(
        page,
        frame,
        appeared_label="after_diagram_add_child",
        source="diagram_add_child",
    )


async def main() -> int:
    args = sys.argv[1:]
    inspect_only = "--inspect-only" in args
    toolbar_test = "--toolbar-test" in args
    settle_test = "--settle-test" in args
    if inspect_only and toolbar_test:
        print(
            "--inspect-only and --toolbar-test cannot be combined",
            file=sys.stderr,
        )
        return 2
    # Defaults + explicit flags isolate this run from any user config file,
    # daily browser profile/config and desktop capture/input paths.
    cfg = AppConfig()
    cfg.logging.console = False
    cfg.tkydive.execute = True
    cfg.tkydive.fake_desktop = False
    cfg.tkydive.browser.enabled = True
    cfg.tkydive.browser.headless = True
    cfg.tkydive.browser.timeout_s = 30.0
    # Inspect-only and toolbar-test modes structurally disable official
    # click/fill/diagram_add_child; toolbar-test only uses its own raw
    # page/frame mouse/locator diagnostics.
    cfg.tkydive.browser.allow_interaction = not (inspect_only or toolbar_test)

    overall_ok = True
    with tempfile.TemporaryDirectory(prefix="tkydive-xmind-probe-") as tmp_home:
        cfg.persistence.home = tmp_home
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        controller = BrowserController(cfg.tkydive.browser, manager)
        try:
            open_result = await _call(
                controller,
                "open",
                {"action": "open", "url": PAGE_URL},
            )
            wait_result = await _call(
                controller,
                "wait_text(frame_url)",
                {
                    "action": "wait_text",
                    "text": CENTRAL_TOPIC,
                    "frame_url": FRAME_URL,
                    "timeout_s": 30,
                },
            )
            inspect_result = await _call(
                controller,
                "inspect",
                {"action": "inspect"},
            )
            frame_inspect_result = await _call(
                controller,
                "inspect(frame_url)",
                {"action": "inspect", "frame_url": FRAME_URL},
            )

            print("\n=== Central Topic read summary ===")
            wait_read = (
                wait_result.get("ok") is True and wait_result.get("found") is True
            )
            main_exact = _exact_origin_path(
                str(open_result.get("url") or ""), PAGE_URL
            ) and _exact_origin_path(str(inspect_result.get("url") or ""), PAGE_URL)
            frames = inspect_result.get("frames")
            child_exact = isinstance(frames, list) and any(
                _exact_origin_path(str(url), FRAME_URL) for url in frames
            )
            svg_texts = frame_inspect_result.get("svg_texts")
            frame_svg_has_central = isinstance(svg_texts, list) and (
                CENTRAL_TOPIC in svg_texts
            )
            print(f"wait_text found Central Topic: {wait_read}")
            print(f"main_page_exact_origin_path: {main_exact}")
            print(f"child_frame_exact_origin_path: {child_exact}")
            print(
                "frame inspect svg_texts contains Central Topic: "
                f"{frame_svg_has_central}"
            )

            if not (open_result.get("ok") is True):
                overall_ok = False
            if not main_exact:
                overall_ok = False
            if not (inspect_result.get("ok") is True):
                overall_ok = False
            if not child_exact:
                overall_ok = False
            if not wait_read:
                overall_ok = False
            if not (frame_inspect_result.get("ok") is True):
                overall_ok = False
            if not frame_svg_has_central:
                overall_ok = False

            page = None
            if controller.started:
                try:
                    page, tab_id = controller._current_page()  # noqa: SLF001
                    print(
                        f"current_tab: {tab_id} "
                        f"url={sanitize_url(page.url) or '<unknown>'}"
                    )
                except Exception as exc:  # noqa: BLE001 - diagnostic only
                    print(f"current_page_unavailable: {type(exc).__name__}: {exc}")
            else:
                print("current_page_unavailable: browser was not started")

            if page is None:
                overall_ok = False
            elif not overall_ok:
                print("skipping canvas probe: preconditions failed")
            else:
                try:
                    await _run_canvas_probe(
                        page,
                        controller,
                        inspect_only=inspect_only,
                        toolbar_test=toolbar_test,
                        settle_test=settle_test,
                    )
                except Exception as exc:  # noqa: BLE001 - report probe failure
                    overall_ok = False
                    print("\n=== direct canvas probe FAILED ===")
                    print(f"{type(exc).__name__}: {str(exc)[:500]}")
        finally:
            try:
                await controller.shutdown()
            finally:
                await manager.shutdown()

    print(f"\noverall_ok: {overall_ok}")
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
