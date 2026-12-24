"""Integration tests: real tkydive.browser MCP calls with local pages + Edge.

Only a local temporary HTTP server on 127.0.0.1 and a dedicated headless Edge
instance launched by tkydive are used. Optional screen capture/input libraries
are blocked in the subprocess via a test-only sitecustomize hook, so no real
desktop screenshot or input occurs.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC = PROJECT_ROOT / "src"
pytestmark = pytest.mark.timeout(120)

_SITECUSTOMIZE = """\
import sys

from PIL import Image, ImageGrab


def _fake_grab(*args, **kwargs):
    return Image.new("RGB", (64, 64), color=(0, 0, 0))


ImageGrab.grab = _fake_grab

for _module_name in ("mss", "pyautogui"):
    sys.modules[_module_name] = None
"""

_HOME_HTML = """<!doctype html>
<html><head><title>Home</title></head><body>
<h1>Home</h1>
<a href="/page2?secret=abc#frag">Page Two</a>
<a href="/dynamic">Dynamic Page</a>
<a href="/redirect">Redirect Page</a>
<a href="/missing">Missing Page</a>
<a href="/download" download>Download Link</a>
<a href="/attachment">Attachment Link</a>
<a href="/page2">Duplicate</a>
<a href="/missing">Duplicate</a>
<a href="javascript:alert(1)">JS Link</a>
<a href="mailto:test@example.com">Mail Link</a>
<a href="/hidden" style="display:none">Hidden Link</a>
<button>Submit</button>
<div style="display:none">Hidden text</div>
</body></html>
"""

_PAGE2_HTML = """<!doctype html>
<html><head><title>Page Two</title></head><body>
<h1>Page Two</h1>
<p>Welcome to page two</p>
<a href="/">Back Home</a>
</body></html>
"""

_DYNAMIC_HTML = """<!doctype html>
<html><head><title>Dynamic</title></head><body>
<h1>Dynamic</h1>
<div id="out">Loading</div>
<script>
setTimeout(function () {
  document.getElementById('out').textContent = 'Delayed ready';
}, 400);
</script>
</body></html>
"""

_DELAYED_HTML = """<!doctype html>
<html><head><title>Delayed Script</title></head><body>
<h1>Delayed Script</h1>
<p>Readable body text</p>
<a href="/page2">Page Two</a>
<div id="out">Loading</div>
<script src="/slow-script.js"></script>
<script>
document.getElementById('out').textContent = 'Delayed ready';
</script>
</body></html>
"""

_EMPTY_HTML = """<!doctype html>
<html><head><title></title></head><body></body></html>
"""

_DELAYED_BODY_HTML = """<!doctype html>
<html><head><title>Delayed Body</title>
<script>
setTimeout(function () {
  var node = document.createElement('div');
  node.id = 'content';
  node.textContent = 'Delayed body ready';
  document.body.appendChild(node);
}, 700);
</script>
</head><body></body></html>
"""

_DEFER_SCRIPT_HTML = """<!doctype html>
<html><head><title>Defer Script</title>
<script defer src="/slow-defer.js"></script>
</head><body>
<h1>Defer Script</h1>
<p>Readable body before defer completes</p>
<a href="/page2">Page Two</a>
</body></html>
"""

_SCRIPT_ONLY_BODY_HTML = """<!doctype html>
<html><head><title>Script Body</title></head><body>
<script>
setTimeout(function () {
  var node = document.createElement('div');
  node.textContent = 'Script body ready';
  document.body.appendChild(node);
}, 700);
</script>
</body></html>
"""

_MISSING_HTML = """<!doctype html>
<html><head><title>Not Found</title></head><body>
<h1>Not Found</h1>
</body></html>
"""

_CONTROLS_HTML = """<!doctype html>
<html><head><title>Controls</title></head><body>
<h1>Controls</h1>
<button role="link" type="button" id="dt-next" onclick="mark('dt')">Next Record</button>
<a role="button" href="#" id="leaflet-zoom" onclick="mark('leaflet'); return false;">Zoom In</a>
<h3 role="tab" aria-controls="tabs-1" id="ui-tab" onclick="mark('tab')">Details Tab</h3>
<div role="tabpanel" id="tabs-1">Panel</div>
<div id="status">Idle</div>
<button type="button" onclick="mark('plain')">Plain Action</button>
<button role="link" type="button" onclick="mark('ambig-a')">Ambiguous Target</button>
<button type="button" onclick="mark('ambig-b')">Ambiguous Target</button>
<button role="link" type="button" onclick="mark('ambig-c')">Tab Button Ambiguous</button>
<h3 role="tab" aria-controls="tabs-2" onclick="mark('ambig-d')">Tab Button Ambiguous</h3>
<button type="button" onclick="mark('mix-a')">Mixed Ambiguous</button>
<a role="button" href="#" onclick="mark('mix-b'); return false;">Mixed Ambiguous</a>
<button role="link" type="button" onclick="mark('dup1')">Same Role Duplicate</button>
<button role="link" type="button" onclick="mark('dup2')">Same Role Duplicate</button>
<a href="#ordinary">Ordinary Link</a>
<a role="button" href="#other" onclick="mark('bad'); return false;">External Href Button</a>
<a role="button" href="#" target="_blank" onclick="mark('bad'); return false;">External Target Button</a>
<a role="button" href="#" download onclick="mark('bad'); return false;">Download Button</a>
<button role="link" type="submit" onclick="mark('bad')">Submit Role Link</button>
<button role="link" type="button" disabled onclick="mark('bad')">Disabled Role Link</button>
<button role="link" type="button" formaction="/page2" onclick="mark('bad')">Form Attr Role Link</button>
<button role="link" type="button" target="_blank" onclick="mark('bad')">Nav Attr Role Link</button>
<button role="link" type="button" href="/evil" onclick="mark('bad')">Href Role Link</button>
<form onsubmit="return false"><h3 role="tab" aria-controls="tabs-3" onclick="mark('bad')">Form Tab</h3></form>
<h3 role="tab" aria-controls="tabs-4" aria-disabled="true" onclick="mark('bad')">Disabled Tab</h3>
<h3 role="tab" aria-controls="tabs-5" style="display:none" onclick="mark('bad')">Hidden Tab</h3>
<h3 role="tab" aria-controls="" onclick="mark('bad')">Empty Controls Tab</h3>
<button role="link" type="button" style="display:none" onclick="mark('bad')">Hidden Role Link</button>
<button role="link" type="button" onclick="mark('bad')">Delete</button>
<div style="height:200px">Spacer</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_CHART_CONTROLS_HTML = """<!doctype html>
<html><head><title>Chart Controls</title></head><body>
<h1>Chart Controls</h1>
<a class="chart-action" onclick="mark('chart')">Randomize</a>
<a class="chart-action extra-class" onclick="mark('chart-extra')">Shuffle Data</a>
<a class="chart-action" href="#other" onclick="mark('bad'); return false;">Chart With Href</a>
<a class="chart-action" role="button" onclick="mark('bad'); return false;">Chart With Role</a>
<a class="chart-action" role="link" onclick="mark('bad'); return false;">Chart Role Link</a>
<a class="not-chart-action" onclick="mark('bad')">Other No Href Anchor</a>
<a class="chart-action-extra" onclick="mark('bad')">Prefix Class Anchor</a>
<a href="#plain">Plain Link</a>
<a class="chart-action" disabled onclick="mark('bad')">Disabled Chart</a>
<a class="chart-action" aria-disabled="true" onclick="mark('bad')">Aria Disabled Chart</a>
<form onsubmit="return false"><a class="chart-action" onclick="mark('bad')">Form Chart</a></form>
<a class="chart-action" target="_blank" onclick="mark('bad')">Nav Attr Chart</a>
<a class="chart-action" onclick="mark('bad')">Delete</a>
<a class="chart-action" onclick="mark('chart-dup')">Duplicate Chart</a>
<a class="chart-action" onclick="mark('chart-dup2')">Duplicate Chart</a>
<button type="button" onclick="mark('dup-button')">Duplicate Chart</button>
<a class="chart-action" style="display:none" onclick="mark('bad')">Hidden Chart</a>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_PAGINATION_HTML = """<!doctype html>
<html><head><title>Pagination</title></head><body>
<h1>Pagination</h1>
""" + "\n".join(
    '<button role="link" type="button" onclick="mark(\'page-%d\')">Page %d</button>'
    % (index, index)
    for index in range(230)
) + """
<button role="link" type="button" onclick="mark('last')">Last Page Action</button>
<button role="link" type="button" onclick="mark('dup-a')">Far Duplicate</button>
<button role="link" type="button" onclick="mark('dup-b')">Far Duplicate</button>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_BASE_HREF_HTML = """<!doctype html>
<html><head><title>Base Href</title><base href="http://127.0.0.1:1/evil/"></head><body>
<h1>Base Href</h1>
<a role="button" href="#" onclick="mark('base-href'); return false;">Base Href Button</a>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_BASE_TARGET_HTML = """<!doctype html>
<html><head><title>Base Target</title><base target="_blank"></head><body>
<h1>Base Target</h1>
<a role="button" href="#" onclick="mark('base-target'); return false;">Base Target Button</a>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_FRAME_PAGE_HTML = """<!doctype html>
<html><head><title>Frame Host</title></head><body>
<h1>Frame Host</h1>
<iframe src="/controls" style="width:800px;height:900px;border:0"></iframe>
</body></html>
"""

_FRAME_AMBIGUOUS_HTML = """<!doctype html>
<html><head><title>Frame Ambiguous</title></head><body>
<h1>Frame Ambiguous</h1>
<iframe src="/controls" style="width:400px;height:400px;border:0"></iframe>
<iframe src="/controls" style="width:400px;height:400px;border:0"></iframe>
</body></html>
"""

_FRAME_OUTER_HTML = """<!doctype html>
<html><head><title>Frame Outer</title></head><body>
<h1>Frame Outer</h1>
<iframe src="/controls" style="width:400px;height:400px;border:0"></iframe>
</body></html>
"""

_FRAME_NESTED_HTML = """<!doctype html>
<html><head><title>Frame Nested</title></head><body>
<h1>Frame Nested</h1>
<iframe src="/frame-outer" style="width:800px;height:800px;border:0"></iframe>
</body></html>
"""

_DIALOG_CLOSE_HTML = """<!doctype html>
<html><head><title>Local Dialog</title></head><body>
<h1>Local Dialog</h1>
<dialog id="dialog-close" open aria-label="Notice">
  <p>Local dialog</p>
  <form method="dialog">
    <button aria-label="Close" onclick="mark('clicked')">×</button>
  </form>
</dialog>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
document.getElementById('dialog-close').addEventListener('close', function () {
  mark('dialog-closed');
});
</script>
</body></html>
"""

_DIALOG_CLOSE_ZH_HTML = """<!doctype html>
<html><head><title>Dialog Close ZH</title></head><body>
<h1>Dialog Close ZH</h1>
<dialog id="dialog-close-zh" open aria-label="提示">
  <p>本地对话框</p>
  <form method="dialog">
    <button aria-label="关闭" onclick="mark('clicked')">关闭</button>
  </form>
</dialog>
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
document.getElementById('dialog-close-zh').addEventListener('close', function () {
  mark('dialog-closed-zh');
});
</script>
</body></html>
"""

_DIALOG_REJECT_TEMPLATE = """<!doctype html>
<html><head><title>Dialog Reject</title></head><body>
<h1>Dialog Reject</h1>
{CONTENT}
<div id="status">Idle</div>
<script>
function mark(kind) {
  document.getElementById('status').textContent = 'Clicked ' + kind;
}
</script>
</body></html>
"""

_DIALOG_REJECT_HTML = {
    "get": """<dialog open><form method="get"><button aria-label="Close" onclick="mark('bad')">×</button></form></dialog>""",
    "post": """<dialog open><form method="post"><button aria-label="Close" onclick="mark('bad')">×</button></form></dialog>""",
    "continue": """<dialog open><form method="dialog"><button aria-label="Continue" onclick="mark('bad')">Continue</button></form></dialog>""",
    "action": """<dialog open><form method="dialog" action="/page2"><button aria-label="Close" onclick="mark('bad')">×</button></form></dialog>""",
    "target": """<dialog open><form method="dialog" target="_blank"><button aria-label="Close" onclick="mark('bad')">×</button></form></dialog>""",
    "formaction": """<dialog open><form method="dialog"><button aria-label="Close" formaction="/page2" onclick="mark('bad')">×</button></form></dialog>""",
    "submit": """<dialog open><form method="dialog"><button type="submit" aria-label="Close" onclick="mark('bad')">×</button></form></dialog>""",
    "outside": """<form method="dialog"><button aria-label="Close" onclick="mark('bad')">×</button></form>""",
}

_XMIND_PAGE_URL = "https://xmind.com/tools/mind-map-maker"
_XMIND_FRAME_URL = "https://app.xmind.com/xmind-embed-editor"

_XMIND_PAGE_HTML = """<!doctype html>
<html><head><title>Mind Map Maker</title></head><body>
<h1>Mind Map Maker</h1>
<iframe src="https://app.xmind.com/xmind-embed-editor" style="width:640px;height:480px;border:0"></iframe>
</body></html>
"""

_XMIND_FRAME_HTML = """<!doctype html>
<html><head><title>Xmind Embed Editor</title>
<style>
  .topic { width: 200px; height: 40px; line-height: 40px; background: #eef; }
  foreignObject.hidden-topic { display: none; }
</style></head><body>
<div class="editor-container" style="position:relative;width:640px;height:530px">
<div class="toolbar" style="height:42px;display:flex;justify-content:center;align-items:center">
  <div class="flex flex-col items-center">
    <span class="text-desktop-caption pointer-events-none">Subtopic</span>
  </div>
</div>
<div class="sheet-viewer active" style="position:relative;width:640px;height:480px">
<svg width="640" height="480" xmlns="http://www.w3.org/2000/svg">
  <foreignObject data-view-type="text" x="10" y="10" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Central Topic</div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="60" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Add Child Topic</div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="110" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic"><span style="display:none">HiddenInside</span>Visible Label</div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="160" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Editable Topic <span contenteditable="true">edit</span></div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="210" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Input Topic <input type="text" value="InputSecret"></div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="260" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Duplicate Topic</div>
  </foreignObject>
  <foreignObject data-view-type="text" x="10" y="310" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Duplicate Topic</div>
  </foreignObject>
  <foreignObject class="hidden-topic" data-view-type="text" x="10" y="360" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Hidden Topic</div>
  </foreignObject>
</svg>
<div id="focus-target" class="" contenteditable="true"
  style="position:absolute;left:0;top:0;width:202px;height:35px;opacity:0;pointer-events:none"></div>
</div>
</div>
<script>
var allowAdd = true;
var focusTarget = document.getElementById('focus-target');
window.__tabCount = 0;
window.__clickCount = 0;
Array.prototype.forEach.call(
  document.querySelectorAll('svg foreignObject[data-view-type="text"]'),
  function (node) {
    node.addEventListener('click', function () {
      window.__clickCount += 1;
      var text = (node.textContent || '').trim();
      allowAdd = text !== 'Add Child Topic';
      if (focusTarget) focusTarget.focus();
    });
  }
);
window.addEventListener('keydown', function (event) {
  if (event.key !== 'Tab') return;
  event.preventDefault();
  window.__tabCount += 1;
  if (!allowAdd) return;
  var svg = document.querySelector('svg');
  var fo = document.createElementNS('http://www.w3.org/2000/svg', 'foreignObject');
  fo.setAttribute('data-view-type', 'text');
  fo.setAttribute('x', '300');
  fo.setAttribute('y', String(20 + window.__tabCount * 50));
  fo.setAttribute('width', '200');
  fo.setAttribute('height', '40');
  fo.innerHTML = '<div xmlns="http://www.w3.org/1999/xhtml" style="width:200px;height:40px;line-height:40px;background:#dfd;">New Child</div>';
  svg.appendChild(fo);
});
</script>
</body></html>
"""

_XMIND_FOCUS_FRAME_TEMPLATE = """<!doctype html>
<html><head><title>Xmind Embed Editor</title>
<style>
  .topic { width: 200px; height: 40px; line-height: 40px; background: #eef; }
</style></head><body>
<div class="editor-container" style="position:relative;width:640px;height:530px">
{TOOLBAR}
<div class="sheet-viewer active" style="position:relative;width:640px;height:480px">
<svg width="640" height="480" xmlns="http://www.w3.org/2000/svg">
  <foreignObject data-view-type="text" x="10" y="10" width="200" height="40">
    <div xmlns="http://www.w3.org/1999/xhtml" class="topic">Central Topic</div>
  </foreignObject>
{EXTRA_CANVAS}
</svg>
{FOCUS_TARGET}
</div>
</div>
<script>
var focusTarget = document.getElementById('focus-target');
window.__tabCount = 0;
window.__clickCount = 0;
Array.prototype.forEach.call(
  document.querySelectorAll('svg foreignObject[data-view-type="text"]'),
  function (node) {
    node.addEventListener('click', function () {
      window.__clickCount += 1;
      if (focusTarget) focusTarget.focus();
    });
  }
);
window.addEventListener('keydown', function (event) {
  if (event.key !== 'Tab') return;
  event.preventDefault();
  window.__tabCount += 1;
  var svg = document.querySelector('svg');
  var fo = document.createElementNS('http://www.w3.org/2000/svg', 'foreignObject');
  fo.setAttribute('data-view-type', 'text');
  fo.setAttribute('x', '300');
  fo.setAttribute('y', String(20 + window.__tabCount * 50));
  fo.setAttribute('width', '200');
  fo.setAttribute('height', '40');
  fo.innerHTML = '<div xmlns="http://www.w3.org/1999/xhtml" style="width:200px;height:40px;line-height:40px;background:#dfd;">New Child</div>';
  svg.appendChild(fo);
});
</script>
</body></html>
"""

_XMIND_FOCUS_TARGETS = {
    "hidden-blank": (
        '<div id="focus-target" class="" contenteditable="true" '
        'style="position:absolute;left:0;top:0;width:202px;height:35px;'
        'opacity:0;pointer-events:none"></div>'
    ),
    "hidden-zwsp-blank": (
        '<div id="focus-target" class="" contenteditable="true" '
        'style="position:absolute;left:0;top:0;width:202px;height:35px;'
        'opacity:0;pointer-events:none">&#8203;</div>'
    ),
    "visible-blank": (
        '<div id="focus-target" class="" contenteditable="true" '
        'style="position:absolute;left:300px;top:400px;width:202px;height:35px;'
        'opacity:1;pointer-events:auto"></div>'
    ),
    "hidden-nonempty": (
        '<div id="focus-target" class="" contenteditable="true" '
        'style="position:absolute;left:0;top:0;width:202px;height:35px;'
        'opacity:0;pointer-events:none">Existing Text</div>'
    ),
}

_XMIND_TOOLBAR_ITEMS = {
    "present": (
        '<div class="toolbar" style="height:42px;display:flex;'
        'justify-content:center;align-items:center">'
        '<div class="flex flex-col items-center">'
        '<span class="text-desktop-caption pointer-events-none">Subtopic</span>'
        '</div></div>'
    ),
    "chinese": (
        '<div class="toolbar" style="height:42px;display:flex;'
        'justify-content:center;align-items:center">'
        '<div class="flex flex-col items-center">'
        '<span class="text-desktop-caption pointer-events-none">子主题</span>'
        '</div></div>'
    ),
    "missing": "",
    "hidden": (
        '<div class="toolbar" style="display:none">'
        '<div class="flex flex-col items-center">'
        '<span class="text-desktop-caption pointer-events-none">Subtopic</span>'
        '</div></div>'
    ),
    "disabled": (
        '<div class="toolbar" style="height:42px;display:flex">'
        '<div class="flex flex-col items-center" aria-disabled="true">'
        '<span class="text-desktop-caption pointer-events-none">Subtopic</span>'
        '</div></div>'
    ),
    "tooltip": (
        '<div class="toolbar" style="height:42px;display:flex">'
        '<div role="tooltip">'
        '<span class="text-desktop-caption pointer-events-none">Subtopic</span>'
        '</div></div>'
    ),
    "canvas-topic": "",
}

_XMIND_EXTRA_CANVAS = {
    "canvas-topic": (
        '<foreignObject data-view-type="text" x="300" y="10" width="200" height="40">'
        '<div xmlns="http://www.w3.org/1999/xhtml" class="topic">'
        '<span class="text-desktop-caption pointer-events-none">Subtopic</span>'
        '</div></foreignObject>'
    ),
}


def _xmind_focus_frame_html(
    focus_mode: str, toolbar_mode: str = "present"
) -> str:
    return (
        _XMIND_FOCUS_FRAME_TEMPLATE.replace(
            "{TOOLBAR}", _XMIND_TOOLBAR_ITEMS[toolbar_mode]
        )
        .replace("{EXTRA_CANVAS}", _XMIND_EXTRA_CANVAS.get(toolbar_mode, ""))
        .replace("{FOCUS_TARGET}", _XMIND_FOCUS_TARGETS[focus_mode])
    )


_FORM_HTML = """<!doctype html>
<html><head><title>Form Demo</title></head><body>
<h1>Form Demo</h1>
<a href="/page2">Page Two</a>
<label for="display-name">Display Name</label>
<input id="display-name" name="display-name" type="text">
<label for="note">Note</label>
<textarea id="note" name="note"></textarea>
<label for="search">Search</label>
<input id="search" name="search" type="search">
<input id="dup1" name="dup1" type="text" aria-label="Duplicate Field">
<input id="dup2" name="dup2" type="text" aria-label="Duplicate Field">
<label for="password">Password</label>
<input id="password" name="password" type="password">
<label for="avatar">Avatar File</label>
<input id="avatar" name="avatar" type="file">
<label for="token">API Token</label>
<input id="token" name="token" type="text">
<label for="count">Count</label>
<input id="count" name="count" type="number">
<input type="hidden" aria-label="Hidden Field" value="hidden">
<input type="text" aria-label="Readonly Field" readonly value="fixed">
<input type="text" aria-label="Disabled Field" disabled>
<button type="button" id="apply" onclick="applyValue()">Apply</button>
<button type="button" id="increment" onclick="increment()">Increment</button>
<button type="button" id="delete">Delete</button>
<button type="button" id="send">Send Message</button>
<button type="button">Duplicate Action</button>
<button type="button">Duplicate Action</button>
<button type="button" style="display:none">Hidden Action</button>
<button type="button" disabled>Disabled Action</button>
<form onsubmit="return false"><button>Apply Form</button></form>
<form onsubmit="return false"><button type="submit">Save Form</button></form>
<div id="status">Idle</div>
<div id="scrollstate">Not scrolled</div>
<div style="height:2000px">Spacer</div>
<div id="bottom">Bottom Marker</div>
<script>
var counter = 0;
var statusEl = document.getElementById('status');
document.getElementById('display-name').addEventListener('input', function () {
  statusEl.textContent = 'Input changed';
});
document.getElementById('note').addEventListener('input', function () {
  statusEl.textContent = 'Note changed';
});
function applyValue() {
  statusEl.textContent = 'Applied: ' + document.getElementById('display-name').value;
}
function increment() {
  counter += 1;
  statusEl.textContent = 'Count ' + counter;
}
window.addEventListener('scroll', function () {
  document.getElementById('scrollstate').textContent =
    window.scrollY > 0 ? 'Scrolled Yes' : 'Not scrolled';
});
</script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D102 - silence test server
        return

    def _send(
        self,
        status: int,
        body: str,
        headers: dict[str, str] | None = None,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path == "/":
            self._send(200, _HOME_HTML)
        elif path == "/form":
            self._send(200, _FORM_HTML)
        elif path == "/controls":
            self._send(200, _CONTROLS_HTML)
        elif path == "/chart-controls":
            self._send(200, _CHART_CONTROLS_HTML)
        elif path == "/pagination":
            self._send(200, _PAGINATION_HTML)
        elif path == "/base-href":
            self._send(200, _BASE_HREF_HTML)
        elif path == "/base-target":
            self._send(200, _BASE_TARGET_HTML)
        elif path == "/frame-page":
            self._send(200, _FRAME_PAGE_HTML)
        elif path == "/dialog-close":
            self._send(200, _DIALOG_CLOSE_HTML)
        elif path == "/dialog-close-zh":
            self._send(200, _DIALOG_CLOSE_ZH_HTML)
        elif path.startswith("/dialog-reject/"):
            content = _DIALOG_REJECT_HTML.get(path[len("/dialog-reject/"):])
            if content is None:
                self._send(404, _MISSING_HTML)
            else:
                self._send(
                    200, _DIALOG_REJECT_TEMPLATE.replace("{CONTENT}", content)
                )
        elif path == "/frame-ambiguous":
            self._send(200, _FRAME_AMBIGUOUS_HTML)
        elif path == "/frame-outer":
            self._send(200, _FRAME_OUTER_HTML)
        elif path == "/frame-nested":
            self._send(200, _FRAME_NESTED_HTML)
        elif path == "/page2":
            self._send(200, _PAGE2_HTML)
        elif path == "/dynamic":
            self._send(200, _DYNAMIC_HTML)
        elif path == "/delayed-script":
            self._send(200, _DELAYED_HTML)
        elif path == "/slow-script.js":
            time.sleep(2.0)
            self._send(
                200,
                "window.__delayedLoaded = true;",
                content_type="application/javascript; charset=utf-8",
            )
        elif path == "/defer-script":
            self._send(200, _DEFER_SCRIPT_HTML)
        elif path == "/slow-defer.js":
            time.sleep(2.0)
            self._send(
                200,
                "window.__deferLoaded = true;",
                content_type="application/javascript; charset=utf-8",
            )
        elif path == "/script-only-body":
            self._send(200, _SCRIPT_ONLY_BODY_HTML)
        elif path == "/empty":
            self._send(200, _EMPTY_HTML)
        elif path == "/delayed-body":
            self._send(200, _DELAYED_BODY_HTML)
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/page2?token=hidden#frag")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/missing":
            self._send(404, _MISSING_HTML)
        elif path == "/slow":
            time.sleep(1.2)
            self._send(200, _PAGE2_HTML)
        elif path == "/attachment":
            self._send(
                200,
                "attachment-body",
                {"Content-Disposition": 'attachment; filename="sample.txt"'},
            )
        elif path == "/download":
            self._send(
                200,
                "download-body",
                {"Content-Disposition": 'attachment; filename="download.txt"'},
            )
        else:
            self._send(404, _MISSING_HTML)


@pytest.fixture(scope="module")
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _server_env(tmp_path: Path, **overrides: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("UCC_")}
    env["UCC_HOME"] = str(tmp_path / "browser-it-home")
    env["UCC_LOGGING__CONSOLE"] = "false"
    env["UCC_VISION__ENABLED"] = "false"
    env["UCC_OCR__ENABLED"] = "false"
    env["UCC_TKYDIVE__EXECUTE"] = "true"
    env["UCC_TKYDIVE__FAKE_DESKTOP"] = "false"
    env["UCC_TKYDIVE__BROWSER__ENABLED"] = "true"
    env["UCC_TKYDIVE__BROWSER__HEADLESS"] = "true"
    env["UCC_TKYDIVE__BROWSER__TIMEOUT_S"] = "0.7"
    isolation_dir = tmp_path / "test-isolation"
    isolation_dir.mkdir(parents=True, exist_ok=True)
    (isolation_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    pythonpath = [str(isolation_dir), str(SRC)]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env.update(overrides)
    return env


async def _with_session(tmp_path: Path, body, **env_overrides: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tkydive"],
        env=_server_env(tmp_path, **env_overrides),
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await body(session)


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


async def _browser(session: ClientSession, arguments: dict) -> dict:
    return _payload(await session.call_tool("tkydive.browser", arguments))


class TestTkydiveBrowserStdio:
    async def test_registration_open_inspect_follow_tabs_switch_back(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert "tkydive.browser" in names
            assert {
                "tkydive.start",
                "tkydive.status",
                "tkydive.pause",
                "tkydive.resume",
                "tkydive.stop",
                "tkydive.update",
            } <= names
            browser_tool = next(t for t in tools.tools if t.name == "tkydive.browser")
            description = browser_tool.description or ""
            assert '"action": "open"' in description
            assert "http://127.0.0.1:8000/" in description
            assert "untrusted" in description.lower()
            assert "diagram_add_child" in description
            assert "foreignObject" in description

            opened = await _browser(session, {"action": "open", "url": local_server + "/"})
            assert opened["ok"] is True, opened
            assert opened["tab_id"] == "tab-1"
            assert opened["title"] == "Home"
            assert opened["url"] == local_server + "/"
            assert opened["status"] == 200
            assert opened["redirected"] is False
            assert opened["redirect_count"] == 0

            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True
            assert inspected["tab_id"] == "tab-1"
            assert inspected["title"] == "Home"
            assert inspected["url"] == local_server + "/"
            assert "Submit" in inspected["buttons"]
            links = {item["name"]: item["url"] for item in inspected["links"]}
            assert links["Page Two"] == local_server + "/page2"
            assert links["Dynamic Page"] == local_server + "/dynamic"
            assert links["JS Link"] is None
            assert links["Mail Link"] is None
            assert "Hidden Link" not in links
            assert "secret" not in json.dumps(inspected)
            assert "Hidden text" not in json.dumps(inspected)

            followed = await _browser(session, {"action": "follow", "name": "Page Two"})
            assert followed["ok"] is True, followed
            assert followed["title"] == "Page Two"
            assert followed["url"] == local_server + "/page2"
            assert followed["status"] == 200
            assert "secret" not in json.dumps(followed)

            waited = await _browser(
                session, {"action": "wait_text", "text": "Welcome to page two"}
            )
            assert waited["ok"] is True
            assert waited["found"] is True
            assert waited["title"] == "Page Two"
            assert waited["tab_id"] == "tab-1"

            backed = await _browser(session, {"action": "back"})
            assert backed["ok"] is True, backed
            assert backed["title"] == "Home"
            assert backed["url"] == local_server + "/"

            second = await _browser(
                session,
                {"action": "open", "url": local_server + "/dynamic", "new_tab": True},
            )
            assert second["ok"] is True, second
            assert second["tab_id"] == "tab-2"
            assert second["title"] == "Dynamic"

            tabs = await _browser(session, {"action": "tabs"})
            assert tabs["ok"] is True
            assert tabs["current_tab_id"] == "tab-2"
            assert [tab["tab_id"] for tab in tabs["tabs"]] == ["tab-1", "tab-2"]
            assert [tab["active"] for tab in tabs["tabs"]] == [False, True]

            switched = await _browser(session, {"action": "switch", "tab_id": "tab-1"})
            assert switched["ok"] is True
            assert switched["tab_id"] == "tab-1"
            assert switched["title"] == "Home"

            switched_back = await _browser(
                session, {"action": "switch", "tab_id": "tab-2"}
            )
            assert switched_back["ok"] is True
            assert switched_back["title"] == "Dynamic"

            reused = await _browser(
                session, {"action": "open", "url": local_server + "/page2?secret=abc#frag"}
            )
            assert reused["ok"] is True, reused
            assert reused["tab_id"] == "tab-2"
            assert reused["title"] == "Page Two"
            assert reused["url"] == local_server + "/page2"
            assert "secret" not in json.dumps(reused)

            # Redirects and HTTP errors are reported with hidden query/fragment.
            redirect = await _browser(session, {"action": "open", "url": local_server + "/redirect"})
            assert redirect["ok"] is True, redirect
            assert redirect["redirected"] is True
            assert redirect["redirect_count"] == 1
            assert redirect["status"] == 200
            assert redirect["url"] == local_server + "/page2"
            assert redirect["redirect_chain"] == [
                local_server + "/redirect",
                local_server + "/page2",
            ]
            assert "hidden" not in json.dumps(redirect)
            assert "token" not in json.dumps(redirect)

            missing = await _browser(session, {"action": "open", "url": local_server + "/missing"})
            assert missing["ok"] is False
            assert missing["error"]["type"] == "HttpError"
            assert missing["error"]["status"] == 404
            assert missing["status"] == 404
            assert missing["title"] == "Not Found"
            assert missing["url"] == local_server + "/missing"
            assert missing["readiness"] == "complete"
            assert isinstance(missing["elapsed_ms"], int)
            assert missing["elapsed_ms"] >= 0
            assert "inspect_available" not in missing

        await _with_session(tmp_path, check)

    async def test_delayed_script_reports_partial_readiness_and_empty_times_out(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/delayed-script"}
            )
            assert opened["ok"] is True, opened
            assert opened["title"] == "Delayed Script"
            assert opened["url"] == local_server + "/delayed-script"
            assert opened["status"] == 200
            assert opened["readiness"] == "partial"
            assert opened["inspect_available"] is True
            assert opened["wait_text_available"] is True
            assert isinstance(opened["elapsed_ms"], int)
            assert opened["elapsed_ms"] >= 0

            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True, inspected
            names = {item["name"] for item in inspected["links"]}
            assert "Page Two" in names

            waited = await _browser(
                session,
                {
                    "action": "wait_text",
                    "text": "Delayed ready",
                    "timeout_s": 4.0,
                },
            )
            assert waited["ok"] is True, waited
            assert waited["found"] is True
            assert waited["title"] == "Delayed Script"

            empty = await _browser(
                session, {"action": "open", "url": local_server + "/empty"}
            )
            assert empty["ok"] is False
            assert empty["error"]["type"] == "TimeoutError"
            assert empty["status"] == 200
            assert empty["readiness"] == "empty"
            assert isinstance(empty["elapsed_ms"], int)

        await _with_session(tmp_path, check)

    async def test_delayed_body_polling_slow_script_and_short_deadline(
        self, tmp_path, local_server
    ):
        async def check_delayed(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/delayed-body"}
            )
            assert opened["ok"] is True, opened
            assert opened["title"] == "Delayed Body"
            assert opened["status"] == 200
            assert opened["redirected"] is False
            assert opened["readiness"] == "complete"
            assert isinstance(opened["elapsed_ms"], int)
            assert opened["elapsed_ms"] >= 500
            assert opened["elapsed_ms"] < 3500

            waited = await _browser(
                session,
                {
                    "action": "wait_text",
                    "text": "Delayed body ready",
                    "timeout_s": 1.5,
                },
            )
            assert waited["ok"] is True, waited
            assert waited["found"] is True

            slow = await _browser(
                session, {"action": "open", "url": local_server + "/delayed-script"}
            )
            assert slow["ok"] is True, slow
            assert slow["status"] == 200
            assert slow["readiness"] == "partial"
            assert isinstance(slow["elapsed_ms"], int)
            # The initial DOMContentLoaded wait is short (~200ms), so the
            # readable page returns partial quickly instead of blocking on
            # the 2s script or the old 1500ms ceiling.
            assert slow["elapsed_ms"] < 1200

            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True, inspected
            names = {item["name"] for item in inspected["links"]}
            assert "Page Two" in names

        await _with_session(
            tmp_path,
            check_delayed,
            UCC_TKYDIVE__BROWSER__TIMEOUT_S="3.0",
        )

        async def check_short_deadline(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/delayed-body"}
            )
            assert opened["ok"] is False, opened
            assert opened["error"]["type"] == "TimeoutError"
            assert opened["status"] == 200
            assert opened["readiness"] == "empty"
            assert isinstance(opened["elapsed_ms"], int)
            # The short browser deadline is honored instead of polling for 4s.
            assert 200 <= opened["elapsed_ms"] < 1500

        await _with_session(
            tmp_path,
            check_short_deadline,
            UCC_TKYDIVE__BROWSER__TIMEOUT_S="0.4",
        )

    async def test_head_defer_script_with_existing_body_returns_fast_partial(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/defer-script"}
            )
            assert opened["ok"] is True, opened
            assert opened["title"] == "Defer Script"
            assert opened["status"] == 200
            assert opened["readiness"] == "partial"
            assert opened["inspect_available"] is True
            assert opened["wait_text_available"] is True
            assert isinstance(opened["elapsed_ms"], int)
            # The defer script blocks DOMContentLoaded for 2s, but the readable
            # body should be reported quickly as partial, never complete.
            assert opened["elapsed_ms"] < 1200

        await _with_session(tmp_path, check)

    async def test_body_inline_script_without_visible_text_waits_for_new_text(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session,
                {"action": "open", "url": local_server + "/script-only-body"},
            )
            assert opened["ok"] is True, opened
            assert opened["title"] == "Script Body"
            assert opened["status"] == 200
            assert opened["readiness"] == "complete"
            assert opened["inspect_available"] is True
            assert isinstance(opened["elapsed_ms"], int)
            # The inline script source must not count as visible body text, so
            # navigation waits for the div appended at ~700ms.
            assert opened["elapsed_ms"] >= 500
            assert opened["elapsed_ms"] < 3500

            waited = await _browser(
                session,
                {
                    "action": "wait_text",
                    "text": "Script body ready",
                    "timeout_s": 1.5,
                },
            )
            assert waited["ok"] is True, waited
            assert waited["found"] is True

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__TIMEOUT_S="3.0",
        )

    async def test_navigation_polling_stops_on_emergency_stop_in_process(
        self, tmp_path, local_server
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 3.0
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)
        try:
            task = asyncio.create_task(
                app.call_tool(
                    "tkydive.browser",
                    {"action": "open", "url": local_server + "/empty"},
                )
            )
            wait_deadline = time.monotonic() + 15.0
            while time.monotonic() < wait_deadline:
                page = controller._pages.get("tab-1")
                if page is not None and not page.is_closed():
                    try:
                        if page.url.endswith("/empty"):
                            break
                    except Exception:
                        pass
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("browser did not start navigation")
            await asyncio.sleep(0.2)
            triggered = time.monotonic()
            desktop.trigger_emergency_stop("test stop")
            result = extract_result(await task)
            elapsed = time.monotonic() - triggered
            assert result["ok"] is False, result
            assert result["error"]["type"] == "EmergencyStopEngaged", result
            assert elapsed < 1.5
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_dynamic_wait_timeout_limits_and_invalid_input(self, tmp_path, local_server):
        async def check(session: ClientSession):
            opened = await _browser(session, {"action": "open", "url": local_server + "/"})
            assert opened["ok"] is True, opened

            # Link safety: ambiguity, missing/hidden, non-http and downloads.
            for name, error_type in [
                ("Duplicate", "AmbiguousLink"),
                ("Missing Link", "LinkNotFound"),
                ("Hidden Link", "LinkNotFound"),
                ("JS Link", "InvalidLink"),
                ("Mail Link", "InvalidLink"),
                ("Download Link", "DownloadBlocked"),
            ]:
                result = await _browser(session, {"action": "follow", "name": name})
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == error_type, (name, result)
                assert result["action"] == "follow"
                assert result["tab_id"] == "tab-1"

            # Attachment without download attribute must not be downloaded.
            attachment = await _browser(
                session, {"action": "follow", "name": "Attachment Link"}
            )
            assert attachment["ok"] is False
            assert attachment["error"]["type"] == "DownloadBlocked"

            # Return to a clean page before dynamic wait tests.
            await _browser(session, {"action": "open", "url": local_server + "/dynamic"})
            early = await _browser(
                session,
                {
                    "action": "wait_text",
                    "text": "Delayed ready",
                    "timeout_s": 0.1,
                },
            )
            assert early["ok"] is False
            assert early["error"]["type"] == "TimeoutError"
            assert early["action"] == "wait_text"
            assert early["timeout_s"] == 0.1

            late = await _browser(
                session,
                {"action": "wait_text", "text": "Delayed ready", "timeout_s": 2.0},
            )
            assert late["ok"] is True
            assert late["found"] is True
            assert late["title"] == "Dynamic"

            nav_timeout = await _browser(
                session, {"action": "open", "url": local_server + "/slow"}
            )
            assert nav_timeout["ok"] is False
            assert nav_timeout["error"]["type"] == "TimeoutError"
            assert nav_timeout["tab_id"] == "tab-1"
            assert nav_timeout["url"] == local_server + "/slow"
            assert nav_timeout["status"] is None
            assert isinstance(nav_timeout["elapsed_ms"], int)
            assert nav_timeout["elapsed_ms"] >= 400

            # Invalid raw arguments are rejected by the argument guard.
            invalid_calls = [
                {"action": "nope"},
                {"action": "tabs", "extra": 1},
                {"action": "open"},
                {"action": "open", "url": "javascript:alert(1)"},
                {"action": "open", "url": "http://user:pass@127.0.0.1/"},
                {"action": "open", "url": local_server + "/", "new_tab": "yes"},
                {"action": "open", "url": local_server + "/", "extra": 1},
                {"action": "switch", "tab_id": "bad id"},
                {"action": "follow", "name": "line\nbreak"},
                {"action": "wait_text", "text": "x", "timeout_s": 0},
                {"action": "wait_text", "text": "x", "timeout_s": True},
            ]
            for arguments in invalid_calls:
                result = await _browser(session, arguments)
                assert result["ok"] is False, arguments
                assert result["error"]["type"] == "ValidationError", (arguments, result)

            unknown_tab = await _browser(
                session, {"action": "switch", "tab_id": "tab-999"}
            )
            assert unknown_tab["ok"] is False
            assert unknown_tab["error"]["type"] == "TabNotFound"

            # The desktop task tool and browser tool are mutually exclusive.
            # (No desktop task is active here, so verify browser still responds.)
            tabs = await _browser(session, {"action": "tabs"})
            assert tabs["ok"] is True

        await _with_session(tmp_path, check)

    async def test_browser_mcp_call_and_cleanup_in_process(self, tmp_path, local_server):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 2.0
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)

        opened = extract_result(
            await app.call_tool(
                "tkydive.browser", {"action": "open", "url": local_server + "/"}
            )
        )
        assert opened["ok"] is True, opened
        assert controller.started is True
        page = controller._pages["tab-1"]
        assert page.is_closed() is False

        # A browser operation is in progress only during the call; the
        # manager can start tasks again after it returns. Conversely, a
        # running desktop task blocks browser tool calls through MCP.
        started = await manager.start(actions=[{"action": "wait", "seconds": 5}])
        assert started["ok"] is True, started
        blocked = extract_result(await app.call_tool("tkydive.browser", {"action": "tabs"}))
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "BusyError"
        await manager.stop(started["task_id"])

        await controller.shutdown()
        assert controller.started is False
        assert controller._pages == {}
        assert page.is_closed() is True
        after = extract_result(await app.call_tool("tkydive.browser", {"action": "tabs"}))
        assert after["ok"] is False
        assert after["error"]["type"] == "ShutdownError"
        await manager.shutdown()


class TestTkydiveBrowserClickTargets:
    async def test_click_new_targets_rejections_and_ambiguity_main_page(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/controls"}
            )
            assert opened["ok"] is True, opened
            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True, inspected
            assert "Details Tab" in inspected["buttons"]
            assert "Next Record" in inspected["buttons"]
            assert "Zoom In" in inspected["buttons"]

            for name, expected_text in (
                ("Next Record", "Clicked dt"),
                ("Zoom In", "Clicked leaflet"),
                ("Details Tab", "Clicked tab"),
            ):
                clicked = await _browser(session, {"action": "click", "name": name})
                assert clicked["ok"] is True, (name, clicked)
                assert clicked["clicked"] is True, (name, clicked)
                assert name not in json.dumps(clicked)
                waited = await _browser(
                    session,
                    {
                        "action": "wait_text",
                        "text": expected_text,
                        "timeout_s": 1.5,
                    },
                )
                assert waited["ok"] is True, (name, waited)

            blocked = [
                ("Ordinary Link", "ButtonNotFound"),
                ("External Href Button", "UnsafeButton"),
                ("External Target Button", "UnsafeButton"),
                ("Download Button", "UnsafeButton"),
                ("Submit Role Link", "UnsafeButton"),
                ("Disabled Role Link", "UnsafeButton"),
                ("Form Attr Role Link", "UnsafeButton"),
                ("Nav Attr Role Link", "UnsafeButton"),
                ("Href Role Link", "UnsafeButton"),
                ("Form Tab", "UnsafeButton"),
                ("Disabled Tab", "UnsafeButton"),
                ("Hidden Tab", "ButtonNotFound"),
                ("Empty Controls Tab", "UnsafeButton"),
                ("Hidden Role Link", "ButtonNotFound"),
                ("Delete", "UnsafeButton"),
            ]
            for name, expected in blocked:
                result = await _browser(session, {"action": "click", "name": name})
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == expected, (name, result)
                assert name not in json.dumps(result)

            for name in (
                "Ambiguous Target",
                "Tab Button Ambiguous",
                "Mixed Ambiguous",
                "Same Role Duplicate",
            ):
                result = await _browser(session, {"action": "click", "name": name})
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == "AmbiguousButton", (name, result)
                assert name not in json.dumps(result)

            still = await _browser(
                session,
                {"action": "wait_text", "text": "Clicked tab", "timeout_s": 0.2},
            )
            assert still["ok"] is True, still

            invalid = await _browser(
                session,
                {
                    "action": "click",
                    "name": "Next Record",
                    "frame_url": local_server + "/controls?x=1",
                },
            )
            assert invalid["ok"] is False
            assert invalid["error"]["type"] == "ValidationError"

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )

    async def test_click_local_dialog_close_and_submission_rejections(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            for path, name, expected_text in (
                ("/dialog-close", "Close", "Clicked dialog-closed"),
                ("/dialog-close-zh", "关闭", "Clicked dialog-closed-zh"),
            ):
                opened = await _browser(
                    session, {"action": "open", "url": local_server + path}
                )
                assert opened["ok"] is True, (path, opened)
                clicked = await _browser(session, {"action": "click", "name": name})
                assert clicked["ok"] is True, (path, clicked)
                assert clicked["clicked"] is True, (path, clicked)
                assert name not in json.dumps(clicked)
                waited = await _browser(
                    session,
                    {
                        "action": "wait_text",
                        "text": expected_text,
                        "timeout_s": 1.5,
                    },
                )
                assert waited["ok"] is True, (path, waited)

            for case, name in (
                ("get", "Close"),
                ("post", "Close"),
                ("continue", "Continue"),
                ("action", "Close"),
                ("target", "Close"),
                ("formaction", "Close"),
                ("submit", "Close"),
                ("outside", "Close"),
            ):
                path = "/dialog-reject/" + case
                opened = await _browser(
                    session, {"action": "open", "url": local_server + path}
                )
                assert opened["ok"] is True, (path, opened)
                rejected = await _browser(
                    session, {"action": "click", "name": name}
                )
                assert rejected["ok"] is False, (case, rejected)
                assert rejected["error"]["type"] == "UnsafeButton", (case, rejected)
                assert rejected["url"] == local_server + path
                assert name not in json.dumps(rejected)
                still = await _browser(
                    session,
                    {"action": "wait_text", "text": "Idle", "timeout_s": 0.5},
                )
                assert still["ok"] is True, (case, still)
                not_clicked = await _browser(
                    session,
                    {"action": "wait_text", "text": "Clicked bad", "timeout_s": 0.2},
                )
                assert not_clicked["ok"] is False, (case, not_clicked)

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )

    async def test_click_pagination_beyond_200_duplicates_and_base_guards(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/pagination"}
            )
            assert opened["ok"] is True, opened
            clicked = await _browser(
                session, {"action": "click", "name": "Last Page Action"}
            )
            assert clicked["ok"] is True, clicked
            assert clicked["clicked"] is True
            waited = await _browser(
                session,
                {"action": "wait_text", "text": "Clicked last", "timeout_s": 1.5},
            )
            assert waited["ok"] is True, waited

            duplicate = await _browser(
                session, {"action": "click", "name": "Far Duplicate"}
            )
            assert duplicate["ok"] is False, duplicate
            assert duplicate["error"]["type"] == "AmbiguousButton", duplicate
            not_clicked = await _browser(
                session,
                {"action": "wait_text", "text": "Clicked dup", "timeout_s": 0.2},
            )
            assert not_clicked["ok"] is False
            assert not_clicked["error"]["type"] == "TimeoutError"

            for path, name in (
                ("/base-href", "Base Href Button"),
                ("/base-target", "Base Target Button"),
            ):
                opened = await _browser(
                    session, {"action": "open", "url": local_server + path}
                )
                assert opened["ok"] is True, (path, opened)
                rejected = await _browser(
                    session, {"action": "click", "name": name}
                )
                assert rejected["ok"] is False, (path, rejected)
                assert rejected["error"]["type"] == "UnsafeButton", (path, rejected)
                assert rejected["url"] == local_server + path
                assert name not in json.dumps(rejected)
                still = await _browser(
                    session,
                    {"action": "wait_text", "text": "Idle", "timeout_s": 0.5},
                )
                assert still["ok"] is True, (path, still)

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
            UCC_TKYDIVE__BROWSER__TIMEOUT_S="2.0",
        )

    async def test_click_frame_url_unique_child_frame_and_rejections(
        self, tmp_path, local_server
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController, sanitize_url
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 2.0
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)

        async def call(arguments: dict) -> dict:
            return extract_result(
                await app.call_tool("tkydive.browser", arguments)
            )

        async def wait_until(predicate, description: str, timeout: float = 10.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                value = predicate()
                if value:
                    return value
                await asyncio.sleep(0.05)
            raise AssertionError(description)

        def child_frames_of(frame) -> list:
            children = getattr(frame, "child_frames", None)
            if callable(children):
                children = children()
            return list(children or [])

        frame_url = local_server + "/controls"
        try:
            opened = await call(
                {"action": "open", "url": local_server + "/frame-page"}
            )
            assert opened["ok"] is True, opened
            page, _tab_id = controller._current_page()
            await wait_until(
                lambda: frame_url in controller._child_frame_urls(page)[0],
                "controls frame did not attach",
            )
            inspected_main = await call({"action": "inspect"})
            assert inspected_main["ok"] is True, inspected_main
            assert frame_url in inspected_main["frames"]
            inspected_frame = await call(
                {"action": "inspect", "frame_url": frame_url}
            )
            assert inspected_frame["ok"] is True, inspected_frame
            assert "Details Tab" in inspected_frame["buttons"]
            ready = await call(
                {
                    "action": "wait_text",
                    "text": "Details Tab",
                    "frame_url": frame_url,
                    "timeout_s": 2.0,
                }
            )
            assert ready["ok"] is True, ready

            for name, expected_text in (
                ("Next Record", "Clicked dt"),
                ("Zoom In", "Clicked leaflet"),
                ("Details Tab", "Clicked tab"),
            ):
                clicked = await call(
                    {"action": "click", "name": name, "frame_url": frame_url}
                )
                assert clicked["ok"] is True, (name, clicked)
                assert clicked["clicked"] is True, (name, clicked)
                assert clicked["frame_url"] == frame_url
                assert name not in json.dumps(clicked)
                waited = await call(
                    {
                        "action": "wait_text",
                        "text": expected_text,
                        "frame_url": frame_url,
                        "timeout_s": 2.0,
                    }
                )
                assert waited["ok"] is True, (name, waited)

            for name, expected in (
                ("Ordinary Link", "ButtonNotFound"),
                ("External Target Button", "UnsafeButton"),
                ("Form Tab", "UnsafeButton"),
                ("Delete", "UnsafeButton"),
            ):
                result = await call(
                    {"action": "click", "name": name, "frame_url": frame_url}
                )
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == expected, (name, result)
                assert name not in json.dumps(result)

            ambiguous_click = await call(
                {
                    "action": "click",
                    "name": "Ambiguous Target",
                    "frame_url": frame_url,
                }
            )
            assert ambiguous_click["ok"] is False
            assert ambiguous_click["error"]["type"] == "AmbiguousButton"

            missing = await call(
                {
                    "action": "click",
                    "name": "Next Record",
                    "frame_url": local_server + "/missing-frame",
                }
            )
            assert missing["ok"] is False
            assert missing["error"]["type"] == "FrameNotFound"

            opened = await call(
                {"action": "open", "url": local_server + "/frame-ambiguous"}
            )
            assert opened["ok"] is True, opened
            page, _tab_id = controller._current_page()
            await wait_until(
                lambda: controller._child_frame_urls(page)[0].count(frame_url) >= 2,
                "duplicate controls frames did not attach",
            )
            ambiguous_frame = await call(
                {
                    "action": "click",
                    "name": "Next Record",
                    "frame_url": frame_url,
                }
            )
            assert ambiguous_frame["ok"] is False
            assert ambiguous_frame["error"]["type"] == "AmbiguousFrame"

            opened = await call(
                {"action": "open", "url": local_server + "/frame-nested"}
            )
            assert opened["ok"] is True, opened
            page, _tab_id = controller._current_page()
            outer_url = local_server + "/frame-outer"

            def nested_ready():
                direct = controller._direct_child_frames(page)
                if len(direct) != 1:
                    return False
                outer = direct[0]
                if sanitize_url(getattr(outer, "url", "") or "") != outer_url:
                    return False
                return any(
                    sanitize_url(getattr(child, "url", "") or "") == frame_url
                    for child in child_frames_of(outer)
                )

            await wait_until(nested_ready, "nested controls frame did not attach")
            nested_click = await call(
                {
                    "action": "click",
                    "name": "Next Record",
                    "frame_url": frame_url,
                }
            )
            assert nested_click["ok"] is False
            assert nested_click["error"]["type"] == "FrameNotFound"
        finally:
            await controller.shutdown()
            await manager.shutdown()


class TestTkydiveBrowserChartAnchor:
    async def test_chart_action_anchor_gating_positive_and_rejections(
        self, tmp_path, local_server
    ):
        async def check_readonly(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/chart-controls"}
            )
            assert opened["ok"] is True, opened
            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True, inspected
            assert "Randomize" in inspected["buttons"]
            assert "Shuffle Data" in inspected["buttons"]
            denied = await _browser(
                session, {"action": "click", "name": "Randomize"}
            )
            assert denied["ok"] is False, denied
            assert denied["error"]["type"] == "ValidationError", denied
            assert "allow_interaction" in denied["error"]["message"]
            still = await _browser(
                session, {"action": "wait_text", "text": "Idle", "timeout_s": 0.5}
            )
            assert still["ok"] is True, still

        await _with_session(tmp_path, check_readonly)

        async def check_interaction(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/chart-controls"}
            )
            assert opened["ok"] is True, opened
            inspected = await _browser(session, {"action": "inspect"})
            assert inspected["ok"] is True, inspected
            assert "Randomize" in inspected["buttons"]
            assert "Shuffle Data" in inspected["buttons"]
            assert "Chart With Href" not in inspected["buttons"]
            assert "Other No Href Anchor" not in inspected["buttons"]

            blocked = [
                ("Chart With Href", "ButtonNotFound"),
                ("Chart With Role", "UnsafeButton"),
                ("Chart Role Link", "ButtonNotFound"),
                ("Other No Href Anchor", "ButtonNotFound"),
                ("Prefix Class Anchor", "ButtonNotFound"),
                ("Plain Link", "ButtonNotFound"),
                ("Disabled Chart", "UnsafeButton"),
                ("Aria Disabled Chart", "UnsafeButton"),
                ("Form Chart", "UnsafeButton"),
                ("Nav Attr Chart", "UnsafeButton"),
                ("Delete", "UnsafeButton"),
                ("Hidden Chart", "ButtonNotFound"),
            ]
            for name, expected in blocked:
                result = await _browser(session, {"action": "click", "name": name})
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == expected, (name, result)
                assert name not in json.dumps(result)

            ambiguous = await _browser(
                session, {"action": "click", "name": "Duplicate Chart"}
            )
            assert ambiguous["ok"] is False, ambiguous
            assert ambiguous["error"]["type"] == "AmbiguousButton", ambiguous
            still = await _browser(
                session, {"action": "wait_text", "text": "Idle", "timeout_s": 0.5}
            )
            assert still["ok"] is True, still

            for name, expected_text in (
                ("Randomize", "Clicked chart"),
                ("Shuffle Data", "Clicked chart-extra"),
            ):
                clicked = await _browser(
                    session, {"action": "click", "name": name}
                )
                assert clicked["ok"] is True, (name, clicked)
                assert clicked["clicked"] is True, (name, clicked)
                assert name not in json.dumps(clicked)
                waited = await _browser(
                    session,
                    {
                        "action": "wait_text",
                        "text": expected_text,
                        "timeout_s": 1.5,
                    },
                )
                assert waited["ok"] is True, (name, waited)

        await _with_session(
            tmp_path,
            check_interaction,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )


class TestTkydiveBrowserBatch:
    async def test_batch_readonly_navigation_actions(self, tmp_path, local_server):
        async def check(session: ClientSession):
            result = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [
                        {"action": "open", "url": local_server + "/"},
                        {"action": "follow", "name": "Page Two"},
                        {
                            "action": "wait_text",
                            "text": "Welcome to page two",
                            "timeout_s": 1.5,
                        },
                        {"action": "back"},
                        {"action": "tabs"},
                        {
                            "action": "open",
                            "url": local_server + "/page2?secret=abc#frag",
                            "new_tab": True,
                        },
                        {"action": "switch", "tab_id": "tab-1"},
                        {"action": "inspect"},
                    ],
                },
            )
            assert result["ok"] is True, result
            assert result["action"] == "batch"
            assert result["failed_step"] is None
            assert result["completed_steps"] == 8
            assert [step["index"] for step in result["steps"]] == list(range(8))
            assert all(
                step["ok"] is True and isinstance(step["elapsed_ms"], int)
                for step in result["steps"]
            )
            assert isinstance(result["total_elapsed_ms"], int)
            steps = result["steps"]
            assert steps[0]["result"]["title"] == "Home"
            assert steps[1]["result"]["title"] == "Page Two"
            assert steps[3]["result"]["title"] == "Home"
            assert steps[4]["result"]["current_tab_id"] == "tab-1"
            assert steps[5]["result"]["tab_id"] == "tab-2"
            assert steps[6]["result"]["tab_id"] == "tab-1"
            assert steps[7]["result"]["title"] == "Home"
            assert "Submit" in steps[7]["result"]["buttons"]
            dumped = json.dumps(result)
            assert "secret" not in dumped and "abc" not in dumped

        await _with_session(tmp_path, check)

    async def test_batch_interactions_no_echo_and_single_actions(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            secret = "Ada Lovelace"
            result = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [
                        {
                            "action": "open",
                            "url": local_server + "/form?secret=abc#frag",
                        },
                        {
                            "action": "fill",
                            "name": "Display Name",
                            "text": secret,
                        },
                        {
                            "action": "wait_text",
                            "text": "Input changed",
                            "timeout_s": 1.5,
                        },
                        {"action": "click", "name": "Apply"},
                        {
                            "action": "wait_text",
                            "text": "Applied: " + secret,
                            "timeout_s": 1.5,
                        },
                        {"action": "scroll", "dy": 600},
                        {
                            "action": "wait_text",
                            "text": "Scrolled Yes",
                            "timeout_s": 1.5,
                        },
                        {"action": "inspect"},
                    ],
                },
            )
            assert result["ok"] is True, result
            assert result["completed_steps"] == 8
            assert result["failed_step"] is None
            steps = result["steps"]
            assert steps[1]["result"]["filled"] is True
            assert steps[1]["result"]["chars"] == len(secret)
            assert steps[3]["result"]["clicked"] is True
            assert steps[5]["result"]["scroll_y"] > 0
            assert "Apply" in steps[7]["result"]["buttons"]
            dumped = json.dumps(result)
            assert secret not in dumped
            assert "secret" not in dumped and "abc" not in dumped

            filled = await _browser(
                session,
                {"action": "fill", "name": "Note", "text": "line1\nline2"},
            )
            assert filled["ok"] is True, filled
            assert filled["filled"] is True
            assert filled["chars"] == len("line1\nline2")
            assert "line1" not in json.dumps(filled)
            clicked = await _browser(session, {"action": "click", "name": "Increment"})
            assert clicked["ok"] is True, clicked
            assert clicked["clicked"] is True
            waited = await _browser(
                session, {"action": "wait_text", "text": "Count 1", "timeout_s": 1.5}
            )
            assert waited["ok"] is True, waited
            scrolled = await _browser(session, {"action": "scroll", "dy": -200})
            assert scrolled["ok"] is True, scrolled
            assert scrolled["scrolled"] is True
            assert isinstance(scrolled["scroll_y"], int)

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )

    async def test_diagram_add_child_gating_and_validation(
        self, tmp_path, local_server
    ):
        frame_url = _XMIND_FRAME_URL

        async def check_readonly(session: ClientSession):
            tools = await session.list_tools()
            browser_tool = next(
                t for t in tools.tools if t.name == "tkydive.browser"
            )
            description = browser_tool.description or ""
            assert "diagram_add_child" in description
            assert "foreignObject" in description
            for arguments in (
                {
                    "action": "diagram_add_child",
                    "frame_url": frame_url,
                    "name": "Central Topic",
                },
                {
                    "action": "batch",
                    "steps": [
                        {
                            "action": "diagram_add_child",
                            "frame_url": frame_url,
                            "name": "Central Topic",
                        }
                    ],
                },
            ):
                result = await _browser(session, arguments)
                assert result["ok"] is False, arguments
                assert result["error"]["type"] == "ValidationError", (
                    arguments,
                    result,
                )
                assert "Central Topic" not in json.dumps(result)
            tabs = await _browser(session, {"action": "tabs"})
            assert tabs["ok"] is True
            assert tabs["tabs"] == []

        await _with_session(tmp_path, check_readonly)

        async def check_interaction(session: ClientSession):
            no_tab = await _browser(
                session,
                {
                    "action": "diagram_add_child",
                    "frame_url": frame_url,
                    "name": "Central Topic",
                },
            )
            assert no_tab["ok"] is False
            assert no_tab["error"]["type"] == "NoTab"
            wrong_frame = await _browser(
                session,
                {
                    "action": "diagram_add_child",
                    "frame_url": "https://example.com/editor",
                    "name": "Central Topic",
                },
            )
            assert wrong_frame["ok"] is False
            assert wrong_frame["error"]["type"] == "ValidationError"
            assert "example.com" not in json.dumps(wrong_frame)
            in_batch = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [
                        {"action": "tabs"},
                        {
                            "action": "diagram_add_child",
                            "frame_url": frame_url,
                            "name": "Central Topic",
                        },
                    ],
                },
            )
            assert in_batch["ok"] is False
            assert in_batch["error"]["type"] == "ValidationError"
            assert "steps" not in in_batch
            assert "Central Topic" not in json.dumps(in_batch)

        await _with_session(
            tmp_path,
            check_interaction,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )

    async def test_diagram_add_child_xmind_flow_with_routed_pages(
        self, tmp_path
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 1.0
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)
        await controller._ensure_browser()
        context = controller._context
        assert context is not None

        async def route_handler(route):
            url = route.request.url
            if url.startswith(_XMIND_PAGE_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_XMIND_PAGE_HTML,
                )
            elif url.startswith(_XMIND_FRAME_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_XMIND_FRAME_HTML,
                )
            else:
                await route.abort()

        await context.route("**/*", route_handler)

        async def call(arguments: dict) -> dict:
            return extract_result(
                await app.call_tool("tkydive.browser", arguments)
            )

        opened = await call({"action": "open", "url": _XMIND_PAGE_URL})
        assert opened["ok"] is True, opened
        page = controller._pages["tab-1"]
        child_urls: list[str] = []
        for _ in range(60):
            child_urls, _ = controller._child_frame_urls(page)
            if _XMIND_FRAME_URL in child_urls:
                break
            await asyncio.sleep(0.05)
        assert _XMIND_FRAME_URL in child_urls, child_urls

        inspected = await call(
            {"action": "inspect", "frame_url": _XMIND_FRAME_URL}
        )
        assert inspected["ok"] is True, inspected
        texts = inspected["svg_texts"]
        assert "Central Topic" in texts
        assert "Add Child Topic" in texts
        assert "Visible Label" in texts
        assert "Duplicate Topic" in texts
        dumped = json.dumps(inspected)
        assert "HiddenInside" not in dumped
        assert "InputSecret" not in dumped
        assert "Editable Topic" not in dumped
        assert "Input Topic" not in dumped
        assert "Hidden Topic" not in dumped

        missing = await call(
            {
                "action": "diagram_add_child",
                "frame_url": _XMIND_FRAME_URL,
                "name": "Missing Topic",
            }
        )
        assert missing["ok"] is False
        assert missing["error"]["type"] == "TopicNotFound"

        ambiguous = await call(
            {
                "action": "diagram_add_child",
                "frame_url": _XMIND_FRAME_URL,
                "name": "Duplicate Topic",
            }
        )
        assert ambiguous["ok"] is False
        assert ambiguous["error"]["type"] == "AmbiguousTopic"

        added = await call(
            {
                "action": "diagram_add_child",
                "frame_url": _XMIND_FRAME_URL,
                "name": "Central Topic",
            }
        )
        assert added["ok"] is True, added
        assert added["action"] == "diagram_add_child"
        assert added["frame_url"] == _XMIND_FRAME_URL
        assert added["clicked"] is True
        assert added["pressed"] == "Tab"
        assert added["nodes_before"] == 8
        assert added["nodes_after"] == 9
        assert added["added_nodes"] == 1
        assert added["verified"] is True
        assert "Central Topic" not in json.dumps(added)

        unverified = await call(
            {
                "action": "diagram_add_child",
                "frame_url": _XMIND_FRAME_URL,
                "name": "Add Child Topic",
            }
        )
        assert unverified["ok"] is False
        assert unverified["error"]["type"] == "WriteUnverified"
        assert unverified["do_not_repeat"] is True
        assert unverified["write_attempted"] is True
        assert unverified["verified"] is False
        assert unverified["tab_pressed"] is True
        assert unverified["nodes_before"] == 9
        assert unverified["nodes_after"] == 9
        assert unverified["added_nodes"] == 0
        assert "do not repeat" in unverified["error"]["message"].lower()
        assert "Add Child Topic" not in json.dumps(unverified)

        child = controller._direct_child_frames(page)[0]
        assert await child.evaluate("() => window.__tabCount") == 2
        assert await child.evaluate("() => window.__clickCount") == 2
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_hidden_blank_focus_allowed_but_visible_or_nonempty_rejected(
        self, tmp_path
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 2.0
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)
        await controller._ensure_browser()
        context = controller._context
        assert context is not None

        focus_mode = {"value": "hidden-blank"}

        async def route_handler(route):
            url = route.request.url
            if url.startswith(_XMIND_PAGE_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_XMIND_PAGE_HTML,
                )
            elif url.startswith(_XMIND_FRAME_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_xmind_focus_frame_html(focus_mode["value"]),
                )
            else:
                await route.abort()

        await context.route("**/*", route_handler)

        async def call(arguments: dict) -> dict:
            return extract_result(
                await app.call_tool("tkydive.browser", arguments)
            )

        async def open_case(mode_name: str):
            focus_mode["value"] = mode_name
            opened = await call(
                {"action": "open", "url": _XMIND_PAGE_URL, "new_tab": True}
            )
            assert opened["ok"] is True, opened
            page, _tab_id = controller._current_page()
            await page.bring_to_front()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                frames = controller._direct_child_frames(page)
                if frames:
                    frame = frames[0]
                    try:
                        ready = await frame.evaluate("() => window.__clickCount")
                        if isinstance(ready, int):
                            return page, frame
                    except Exception:  # noqa: BLE001 - frame still loading
                        pass
                await asyncio.sleep(0.05)
            raise AssertionError(
                f"xmind child frame did not become ready for {mode_name}"
            )

        try:
            for mode_name in ("hidden-blank", "hidden-zwsp-blank"):
                _page, hidden_frame = await open_case(mode_name)
                added = await call(
                    {
                        "action": "diagram_add_child",
                        "frame_url": _XMIND_FRAME_URL,
                        "name": "Central Topic",
                    }
                )
                assert added["ok"] is True, (mode_name, added)
                assert added["clicked"] is True, mode_name
                assert added["pressed"] == "Tab", mode_name
                assert added["nodes_before"] == 1, mode_name
                assert added["nodes_after"] == 2, mode_name
                assert added["added_nodes"] == 1, mode_name
                assert added["verified"] is True, mode_name
                assert await hidden_frame.evaluate(
                    "() => document.activeElement && document.activeElement.id"
                ) == "focus-target"
                assert await hidden_frame.evaluate("() => window.__clickCount") == 1
                assert await hidden_frame.evaluate("() => window.__tabCount") == 1

            for mode_name in ("visible-blank", "hidden-nonempty"):
                _page, frame = await open_case(mode_name)
                rejected = await call(
                    {
                        "action": "diagram_add_child",
                        "frame_url": _XMIND_FRAME_URL,
                        "name": "Central Topic",
                    }
                )
                assert rejected["ok"] is False, (mode_name, rejected)
                assert rejected["error"]["type"] == "UnsafeFocus", (
                    mode_name,
                    rejected,
                )
                assert rejected["write_attempted"] is True
                assert rejected["tab_pressed"] is False
                assert rejected["do_not_repeat"] is True
                assert rejected["nodes_before"] == 1
                assert await frame.evaluate(
                    "() => document.activeElement && document.activeElement.id"
                ) == "focus-target"
                assert await frame.evaluate("() => window.__clickCount") == 1
                assert await frame.evaluate("() => window.__tabCount") == 0
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_diagram_add_child_refuses_tab_when_toolbar_is_missing(
        self, tmp_path
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 0.45
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)
        await controller._ensure_browser()
        context = controller._context
        assert context is not None

        toolbar_mode = {"value": "missing"}

        async def route_handler(route):
            url = route.request.url
            if url.startswith(_XMIND_PAGE_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_XMIND_PAGE_HTML,
                )
            elif url.startswith(_XMIND_FRAME_URL):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_xmind_focus_frame_html(
                        "hidden-blank", toolbar_mode["value"]
                    ),
                )
            else:
                await route.abort()

        await context.route("**/*", route_handler)

        async def call(arguments: dict) -> dict:
            return extract_result(
                await app.call_tool("tkydive.browser", arguments)
            )

        async def open_case(mode_name: str):
            toolbar_mode["value"] = mode_name
            opened = await call(
                {"action": "open", "url": _XMIND_PAGE_URL, "new_tab": True}
            )
            assert opened["ok"] is True, opened
            page, _tab_id = controller._current_page()
            await page.bring_to_front()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                frames = controller._direct_child_frames(page)
                if frames:
                    frame = frames[0]
                    try:
                        ready = await frame.evaluate("() => window.__clickCount")
                        if isinstance(ready, int):
                            return page, frame
                    except Exception:  # noqa: BLE001 - frame still loading
                        pass
                await asyncio.sleep(0.05)
            raise AssertionError(
                f"xmind child frame did not become ready for {mode_name}"
            )

        try:
            for mode_name, expected_reason in (
                ("missing", "no exact subtopic or 子主题 toolbar label was found"),
                ("hidden", "the toolbar label is hidden"),
                ("disabled", "the toolbar label is disabled"),
                ("tooltip", "only a tooltip label was found"),
                ("canvas-topic", "only a canvas topic label was found"),
            ):
                _page, frame = await open_case(mode_name)
                rejected = await call(
                    {
                        "action": "diagram_add_child",
                        "frame_url": _XMIND_FRAME_URL,
                        "name": "Central Topic",
                    }
                )
                assert rejected["ok"] is False, (mode_name, rejected)
                assert rejected["error"]["type"] == "UnsafeFocus", (
                    mode_name,
                    rejected,
                )
                assert rejected["write_attempted"] is True, mode_name
                assert rejected["tab_pressed"] is False, mode_name
                assert rejected["do_not_repeat"] is True, mode_name
                assert rejected["nodes_before"] == (
                    2 if mode_name == "canvas-topic" else 1
                ), mode_name
                message = rejected["error"]["message"].lower()
                assert "toolbar" in message, (mode_name, message)
                assert "tab was not pressed" in message, (mode_name, message)
                assert expected_reason in message, (mode_name, message)
                assert await frame.evaluate("() => window.__clickCount") == 1, (
                    mode_name
                )
                assert await frame.evaluate("() => window.__tabCount") == 0, (
                    mode_name
                )
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_batch_validation_and_readonly_gating(self, tmp_path, local_server):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/form"}
            )
            assert opened["ok"] is True, opened
            invalid = [
                {"action": "click", "name": "Apply"},
                {"action": "fill", "name": "Display Name", "text": "Ada"},
                {
                    "action": "batch",
                    "steps": [
                        {"action": "open", "url": local_server + "/form"},
                        {"action": "fill", "name": "Display Name", "text": "Ada"},
                    ],
                },
                {
                    "action": "batch",
                    "steps": [
                        {"action": "batch", "steps": [{"action": "tabs"}]}
                    ],
                },
                {"action": "batch", "steps": []},
                {"action": "batch", "steps": [{"action": "tabs"}] * 21},
                {"action": "batch", "steps": ["tabs"]},
                {"action": "batch", "steps": [{"action": "tabs", "extra": 1}]},
                {"action": "scroll", "dy": 2001},
                {"action": "scroll", "dy": -2001},
                {"action": "scroll", "dy": True},
                {"action": "scroll", "dy": 1.5},
                {"action": "scroll"},
                {"action": "click", "name": ""},
                {"action": "fill", "name": "Display Name", "text": ""},
                {"action": "fill", "name": "Display Name", "text": "x" * 10001},
            ]
            for arguments in invalid:
                result = await _browser(session, arguments)
                assert result["ok"] is False, arguments
                assert result["error"]["type"] == "ValidationError", (arguments, result)
                assert "Ada" not in json.dumps(result)
            waited = await _browser(
                session, {"action": "wait_text", "text": "Idle", "timeout_s": 1.0}
            )
            assert waited["ok"] is True, waited
            readonly = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [{"action": "scroll", "dy": 100}, {"action": "inspect"}],
                },
            )
            assert readonly["ok"] is True, readonly
            assert readonly["completed_steps"] == 2

        await _with_session(tmp_path, check)

    async def test_batch_unsafe_targets_and_fail_fast_no_replay(
        self, tmp_path, local_server
    ):
        async def check(session: ClientSession):
            opened = await _browser(
                session,
                {"action": "open", "url": local_server + "/form?secret=abc#frag"},
            )
            assert opened["ok"] is True, opened
            secret = "TopSecretFillValue"
            fills = [
                ("Password", {"UnsafeField"}),
                ("API Token", {"UnsafeField"}),
                ("Avatar File", {"FieldNotFound", "UnsafeField"}),
                ("Hidden Field", {"FieldNotFound", "UnsafeField"}),
                ("Count", {"FieldNotFound", "UnsafeField"}),
                ("Readonly Field", {"UnsafeField"}),
                ("Disabled Field", {"FieldNotFound", "UnsafeField"}),
                ("Duplicate Field", {"AmbiguousField"}),
                ("Missing Field", {"FieldNotFound"}),
            ]
            for name, expected in fills:
                result = await _browser(
                    session, {"action": "fill", "name": name, "text": secret}
                )
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] in expected, (name, result)
                dumped = json.dumps(result)
                assert secret not in dumped and name not in dumped

            clicks = [
                ("Delete", "UnsafeButton"),
                ("Send Message", "UnsafeButton"),
                ("Apply Form", "UnsafeButton"),
                ("Save Form", "UnsafeButton"),
                ("Duplicate Action", "AmbiguousButton"),
                ("Hidden Action", "ButtonNotFound"),
                ("Disabled Action", "UnsafeButton"),
                ("Missing Action", "ButtonNotFound"),
            ]
            for name, expected in clicks:
                result = await _browser(session, {"action": "click", "name": name})
                assert result["ok"] is False, (name, result)
                assert result["error"]["type"] == expected, (name, result)
                assert name not in json.dumps(result)

            result = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [
                        {"action": "open", "url": local_server + "/form"},
                        {"action": "click", "name": "Increment"},
                        {"action": "click", "name": "Missing Action"},
                        {"action": "click", "name": "Increment"},
                    ],
                },
            )
            assert result["ok"] is False
            assert result["failed_step"] == 2
            assert result["completed_steps"] == 2
            assert len(result["steps"]) == 3
            assert result["error"]["type"] == "ButtonNotFound"
            assert result["steps"][1]["result"]["clicked"] is True
            waited = await _browser(
                session, {"action": "wait_text", "text": "Count 1", "timeout_s": 1.5}
            )
            assert waited["ok"] is True, waited
            not_replayed = await _browser(
                session, {"action": "wait_text", "text": "Count 2", "timeout_s": 0.2}
            )
            assert not_replayed["ok"] is False
            assert not_replayed["error"]["type"] == "TimeoutError"

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
        )

    async def test_batch_total_timeout_stops_remaining(self, tmp_path, local_server):
        async def check(session: ClientSession):
            opened = await _browser(
                session, {"action": "open", "url": local_server + "/form"}
            )
            assert opened["ok"] is True, opened
            result = await _browser(
                session,
                {
                    "action": "batch",
                    "steps": [
                        {
                            "action": "wait_text",
                            "text": "Never Appears",
                            "timeout_s": 5,
                        },
                        {"action": "click", "name": "Increment"},
                    ],
                },
            )
            assert result["ok"] is False
            assert result["failed_step"] == 0
            assert result["completed_steps"] == 0
            assert len(result["steps"]) == 1
            assert result["error"]["type"] == "TimeoutError"
            assert result["total_elapsed_ms"] >= 250
            waited = await _browser(
                session, {"action": "wait_text", "text": "Idle", "timeout_s": 1.0}
            )
            assert waited["ok"] is True, waited

        await _with_session(
            tmp_path,
            check,
            UCC_TKYDIVE__BROWSER__ALLOW_INTERACTION="true",
            UCC_TKYDIVE__BROWSER__BATCH_TIMEOUT_S="0.4",
        )

    async def test_batch_mutex_lock_and_emergency_in_process(
        self, tmp_path, local_server
    ):
        pytest.importorskip("playwright")
        from tests.mocks.tkydive_mocks import make_config
        from tkydive.browser import BrowserController
        from tkydive.desktop import FakeDesktop
        from tkydive.manager import TaskManager
        from tkydive.server import create_tkydive_app
        from universal_computer.mcp.compat import extract_result

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.headless = True
        cfg.tkydive.browser.timeout_s = 1.0
        cfg.tkydive.browser.allow_interaction = True
        cfg.tkydive.browser.batch_timeout_s = 5.0
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        app = create_tkydive_app(manager=manager, config=cfg)
        controller = app.tkydive_browser
        assert isinstance(controller, BrowserController)

        async def call_browser(arguments: dict) -> dict:
            return extract_result(await app.call_tool("tkydive.browser", arguments))

        opened = await call_browser(
            {"action": "open", "url": local_server + "/form"}
        )
        assert opened["ok"] is True, opened

        started = await manager.start(actions=[{"action": "wait", "seconds": 5}])
        assert started["ok"] is True, started
        blocked = await call_browser(
            {"action": "batch", "steps": [{"action": "tabs"}]}
        )
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "BusyError"
        await manager.stop(started["task_id"])

        first = asyncio.create_task(
            call_browser(
                {
                    "action": "batch",
                    "steps": [
                        {
                            "action": "wait_text",
                            "text": "Never Appears",
                            "timeout_s": 0.3,
                        }
                    ],
                }
            )
        )
        await asyncio.sleep(0.05)
        busy = await manager.start(actions=[{"action": "click", "x": 1, "y": 1}])
        assert busy["ok"] is False
        assert busy["error"]["type"] == "BusyError"
        second = asyncio.create_task(call_browser({"action": "tabs"}))
        await asyncio.sleep(0.05)
        assert not second.done()
        first_result = await first
        assert first_result["ok"] is False
        assert first_result["error"]["type"] == "TimeoutError"
        second_result = await second
        assert second_result["ok"] is True

        started = await manager.start(actions=[{"action": "wait", "seconds": 5}])
        assert started["ok"] is True, started
        await manager.stop(started["task_id"])

        async def trigger_emergency() -> None:
            await asyncio.sleep(0.15)
            desktop.trigger_emergency_stop("test emergency")

        trigger = asyncio.create_task(trigger_emergency())
        emergency = await call_browser(
            {
                "action": "batch",
                "steps": [
                    {
                        "action": "wait_text",
                        "text": "Never Appears",
                        "timeout_s": 2.0,
                    },
                    {"action": "click", "name": "Increment"},
                ],
            }
        )
        await trigger
        assert emergency["ok"] is False
        assert emergency["failed_step"] == 0
        assert emergency["error"]["type"] == "EmergencyStopEngaged"
        assert len(emergency["steps"]) == 1
        after = await call_browser({"action": "tabs"})
        assert after["ok"] is False
        assert after["error"]["type"] == "EmergencyStopEngaged"

        await controller.shutdown()
        await manager.shutdown()
