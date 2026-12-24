"""Node/mock-chrome tests for the MV3 extension and pure DOM functions."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXTENSION_DIR = PROJECT_ROOT / "extension"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

DOM_HARNESS = r'''
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const dom = await import(pathToFileURL(process.argv[2]).href);
const ORIGIN = 'http://127.0.0.1:8000';

class FakeElement {
  constructor(options = {}) {
    this.tagName = String(options.tag || 'A').toUpperCase();
    this.attrs = { ...(options.attrs || {}) };
    this.innerText = options.text ?? '';
    this.textContent = options.text ?? '';
    this.visible = options.visible !== false;
    this.style = options.style || {};
    this.imgAlt = options.imgAlt ?? null;
    this.rect = options.rect || { width: 100, height: 20 };
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null;
  }
  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name);
  }
  getBoundingClientRect() {
    return this.visible ? this.rect : { width: 0, height: 0 };
  }
  querySelector(selector) {
    if (selector === 'img[alt]' && this.imgAlt !== null) {
      return { getAttribute: (name) => (name === 'alt' ? this.imgAlt : null) };
    }
    return null;
  }
}

let currentLinks = [];
let currentButtons = [];
let scrollHeight = 5000;

const document = {
  title: 'Home',
  baseURI: ORIGIN + '/index',
  documentElement: { get scrollHeight() { return scrollHeight; } },
  body: {
    innerText: 'Welcome to page two',
    textContent: 'Welcome to page two',
    get scrollHeight() { return scrollHeight; },
  },
  querySelectorAll(selector) {
    if (selector === 'a[href], [role="link"]') {
      return currentLinks.filter((el) => el.hasAttribute('href') || el.getAttribute('role') === 'link');
    }
    if (selector === 'a[href]') {
      return currentLinks.filter((el) => el.hasAttribute('href'));
    }
    if (selector.startsWith('button')) return currentButtons;
    return [];
  },
};
const window = {
  innerHeight: 800,
  scrollY: 0,
  pageYOffset: 0,
  getComputedStyle(el) {
    return {
      display: el.visible ? 'block' : 'none',
      visibility: 'visible',
      opacity: '1',
      ...el.style,
    };
  },
  scrollBy(dx, dy) {
    this.scrollY = Math.max(0, this.scrollY + dy);
    this.pageYOffset = this.scrollY;
  },
};
const location = { href: ORIGIN + '/index?secret=1#frag' };
globalThis.window = window;
globalThis.document = document;
globalThis.location = location;

// Pure helpers.
assert.equal(dom.cleanText(' a\n\tb  c ', 200), 'a b c');
assert.equal(dom.cleanText(null), '');
assert.equal(dom.cleanText('x'.repeat(300), 200).length, 200);
assert.equal(dom.sanitizeUrl('https://user:pass@Example.com:443/a?x=1#y'), 'https://example.com/a');
assert.equal(dom.sanitizeUrl('javascript:alert(1)'), '');
assert.equal(dom.sanitizeUrl('file:///etc/passwd'), '');
assert.equal(dom.originOf('http://Example.com:80/a?x=1'), 'http://example.com');
assert.equal(dom.originOf('javascript:alert(1)'), '');

// Inspect: visibility, sanitization, download/dangerous links and buttons.
currentLinks = [
  new FakeElement({ attrs: { href: '/page2?secret=1#frag' }, text: 'Page Two' }),
  new FakeElement({ attrs: { href: '/hidden' }, text: 'Hidden', visible: false }),
  new FakeElement({ attrs: { href: '/file', download: '' }, text: 'Download' }),
  new FakeElement({ attrs: { href: 'javascript:alert(1)' }, text: 'JS' }),
  new FakeElement({ attrs: { href: 'https://evil.example/x?q=1' }, text: 'External' }),
  new FakeElement({ attrs: { role: 'link' }, text: 'Role Link' }),
];
currentButtons = [
  new FakeElement({ tag: 'BUTTON', text: 'Submit' }),
  new FakeElement({ tag: 'BUTTON', text: 'Hidden Button', visible: false }),
  new FakeElement({ tag: 'INPUT', attrs: { type: 'button', value: 'Click' } }),
  new FakeElement({ tag: 'DIV', attrs: { role: 'button' }, text: 'Role Button' }),
];
let inspected = dom.inspectPage({ limit: 30, scan: 300 });
assert.equal(inspected.title, 'Home');
assert.equal(inspected.url, ORIGIN + '/index');
assert.deepEqual(inspected.links, [
  { name: 'Page Two', url: ORIGIN + '/page2' },
  { name: 'Download', url: null },
  { name: 'JS', url: null },
  { name: 'External', url: 'https://evil.example/x' },
  { name: 'Role Link', url: null },
]);
assert.deepEqual(inspected.buttons, ['Submit', 'Click', 'Role Button']);
assert.equal(inspected.truncated, false);

const manyLinks = [];
for (let i = 0; i < 40; i++) {
  manyLinks.push(new FakeElement({ attrs: { href: '/p' + i }, text: 'Link ' + i }));
}
currentLinks = manyLinks;
inspected = dom.inspectPage({ limit: 30, scan: 300 });
assert.equal(inspected.links.length, 30);
assert.equal(inspected.truncated, true);

// Follow: exact unique visible normal link, same-origin only.
currentLinks = [
  new FakeElement({ attrs: { href: '/page2?secret=1#frag' }, text: 'Page Two' }),
  new FakeElement({ attrs: { href: '/hidden' }, text: 'Hidden', visible: false }),
  new FakeElement({ attrs: { href: '/page2' }, text: 'Page Two', visible: false }),
  new FakeElement({ attrs: { href: '/file', download: '' }, text: 'Download' }),
  new FakeElement({ attrs: { href: 'javascript:alert(1)' }, text: 'JS' }),
  new FakeElement({ attrs: { href: 'https://evil.example/x' }, text: 'External' }),
  new FakeElement({ attrs: { href: '/blank', target: '_blank' }, text: 'Blank' }),
  new FakeElement({ attrs: { href: 'mailto:test@example.com' }, text: 'Mail' }),
];
assert.deepEqual(dom.resolveFollowLink('Page Two'), {
  url: ORIGIN + '/page2?secret=1#frag',
  title: 'Home',
});
assert.deepEqual(dom.resolveFollowLink('Hidden'), { error: 'LinkNotFound' });
assert.deepEqual(dom.resolveFollowLink('Missing'), { error: 'LinkNotFound' });
assert.deepEqual(dom.resolveFollowLink('Download'), { error: 'DownloadBlocked' });
assert.deepEqual(dom.resolveFollowLink('JS'), { error: 'InvalidLink' });
assert.deepEqual(dom.resolveFollowLink('Mail'), { error: 'InvalidLink' });
assert.deepEqual(dom.resolveFollowLink('External'), { error: 'CrossOriginLink' });
assert.deepEqual(dom.resolveFollowLink('Blank'), { error: 'InvalidLink' });
currentLinks.push(new FakeElement({ attrs: { href: '/page2b' }, text: 'Page Two' }));
assert.deepEqual(dom.resolveFollowLink('Page Two'), { error: 'AmbiguousLink' });

const tooMany = [];
for (let i = 0; i < 301; i++) {
  tooMany.push(new FakeElement({ attrs: { href: '/p' + i }, text: 'L' + i }));
}
currentLinks = tooMany;
assert.deepEqual(dom.resolveFollowLink('L0'), { error: 'PageTooLarge' });

// Scroll: bounded steps/pixels, flags.
scrollHeight = 5000;
window.innerHeight = 800;
window.scrollY = 0;
let scrolled = dom.scrollPage('down', 2);
assert.equal(scrolled.scroll_y, 1280);
assert.equal(scrolled.at_top, false);
assert.equal(scrolled.at_bottom, false);
assert.equal(scrolled.url, ORIGIN + '/index');
assert.deepEqual(dom.scrollPage('down', 4), { error: 'ValidationError' });
assert.deepEqual(dom.scrollPage('sideways', 1), { error: 'ValidationError' });
scrolled = dom.scrollPage('up', 1);
assert.equal(scrolled.scroll_y, 640);
window.innerHeight = 2000;
window.scrollY = 0;
scrolled = dom.scrollPage('down', 3);
assert.equal(scrolled.scroll_y, 2400);
window.innerHeight = 800;
window.scrollY = 1920;
scrollHeight = 2000;
scrolled = dom.scrollPage('down', 1);
assert.equal(scrolled.at_bottom, true);

// wait_text: normalized visible text and short timeout.
assert.equal((await dom.waitForVisibleText('Welcome to page two', 100)).found, true);
assert.equal((await dom.waitForVisibleText('Welcome   to page two', 100)).found, true);
const started = Date.now();
const missing = await dom.waitForVisibleText('missing text', 40);
assert.equal(missing.found, false);
assert.ok(Date.now() - started >= 25);

console.log(JSON.stringify({ ok: true }));
'''


BACKGROUND_HARNESS = r'''
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const [backgroundPath, scenario] = process.argv.slice(2);
const EXT_ID = 'a'.repeat(32);
const REQ1 = '1'.repeat(32);
const REQ2 = '2'.repeat(32);
const ORIGIN = 'http://127.0.0.1:8000';

function makeEvent() {
  const listeners = [];
  return {
    addListener(fn) { listeners.push(fn); },
    removeListener(fn) {
      const index = listeners.indexOf(fn);
      if (index >= 0) listeners.splice(index, 1);
    },
    emit(...args) {
      for (const fn of [...listeners]) fn(...args);
    },
  };
}

const state = {
  ports: [],
  badges: new Map(),
  titles: new Map(),
  globalBadge: '',
  globalTitle: '',
  scriptCalls: [],
  updateCalls: [],
  connectCalls: 0,
  tabs: new Map([
    [1, { id: 1, active: true, url: ORIGIN + '/', title: 'Home' }],
    [2, { id: 2, active: false, url: ORIGIN + '/other', title: 'Other' }],
  ]),
  executeHandler: null,
  connectMode: 'ok',
  helloMode: 'ok',
  pendingResolve: null,
};

function clone(value) { return { ...value }; }

function makePort(name) {
  const port = {
    name,
    sent: [],
    disconnected: false,
    onMessage: makeEvent(),
    onDisconnect: makeEvent(),
    postMessage(message) {
      if (this.disconnected) throw new Error('port disconnected');
      this.sent.push(message);
      if (message.type === 'hello') {
        if (state.helloMode === 'ok') {
          queueMicrotask(() => { if (!this.disconnected) this._receive({ v: 1, type: 'hello_ok' }); });
        } else if (state.helloMode === 'disconnect') {
          queueMicrotask(() => { if (!this.disconnected) this._hostDisconnect(); });
        }
      }
    },
    disconnect() {
      if (this.disconnected) return;
      this.disconnected = true;
      this.onDisconnect.emit();
    },
    _receive(message) {
      if (!this.disconnected) this.onMessage.emit(message);
    },
    _hostDisconnect() {
      if (this.disconnected) return;
      this.disconnected = true;
      this.onDisconnect.emit();
    },
  };
  state.ports.push(port);
  return port;
}

const chrome = {
  runtime: {
    id: EXT_ID,
    lastError: undefined,
    connectNative(name) {
      state.connectCalls += 1;
      if (state.connectMode === 'fail') throw new Error('native host not found');
      return makePort(name);
    },
  },
  action: {
    onClicked: makeEvent(),
    setBadgeText(details) {
      if (details.tabId === undefined) state.globalBadge = details.text;
      else state.badges.set(details.tabId, details.text);
      return Promise.resolve();
    },
    setBadgeBackgroundColor(details) { return Promise.resolve(details); },
    setTitle(details) {
      if (details.tabId === undefined) state.globalTitle = details.title;
      else state.titles.set(details.tabId, details.title);
      return Promise.resolve();
    },
  },
  tabs: {
    onActivated: makeEvent(),
    onRemoved: makeEvent(),
    onUpdated: makeEvent(),
    get(tabId) {
      const tab = state.tabs.get(tabId);
      if (!tab) return Promise.reject(new Error('No tab with id ' + tabId));
      return Promise.resolve(clone(tab));
    },
    query() { return Promise.resolve(Array.from(state.tabs.values()).map(clone)); },
    update(tabId, props) {
      state.updateCalls.push({ tabId, props: { ...props } });
      return Promise.resolve().then(async () => {
        const tab = state.tabs.get(tabId);
        if (!tab) throw new Error('No tab with id ' + tabId);
        if (props.url) tab.url = props.url;
        if (props.url && props.url.includes('/page2')) tab.title = 'Page Two';
        chrome.tabs.onUpdated.emit(tabId, { status: 'loading', url: tab.url }, clone(tab));
        await new Promise((resolve) => setTimeout(resolve, 0));
        chrome.tabs.onUpdated.emit(tabId, { status: 'complete' }, clone(tab));
        return clone(tab);
      });
    },
  },
  scripting: {
    async executeScript(call) {
      const entry = { tabId: call.target.tabId, funcName: call.func.name, args: call.args };
      state.scriptCalls.push(entry);
      if (state.executeHandler) {
        const result = await state.executeHandler(entry);
        return [{ result }];
      }
      if (entry.funcName === 'inspectPage') {
        return [{ result: {
          title: 'Home',
          url: ORIGIN + '/page?secret=1#frag',
          links: [
            { name: 'Page Two', url: ORIGIN + '/page2?x=1#y' },
            { name: 'JS', url: 'javascript:alert(1)' },
          ],
          buttons: ['Submit'],
          truncated: false,
        } }];
      }
      if (entry.funcName === 'scrollPage') {
        return [{ result: {
          title: 'Home',
          url: ORIGIN + '/?x=1#frag',
          scroll_y: 800,
          at_top: false,
          at_bottom: false,
        } }];
      }
      if (entry.funcName === 'resolveFollowLink') {
        return [{ result: { url: ORIGIN + '/page2?secret=1#frag', title: 'Home' } }];
      }
      if (entry.funcName === 'waitForVisibleText') {
        return [{ result: { title: 'Home', url: ORIGIN + '/', found: true } }];
      }
      throw new Error('unexpected script ' + entry.funcName);
    },
  },
};
globalThis.chrome = chrome;
await import(pathToFileURL(backgroundPath).href);

const flush = async (rounds = 6) => {
  for (let i = 0; i < rounds; i++) await new Promise((resolve) => setTimeout(resolve, 0));
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(condition, timeout = 2500) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    if (await condition()) return;
    await sleep(5);
  }
  throw new Error('waitFor timed out');
}

await flush(12);

async function authorizeTab1() {
  const before = state.ports.length;
  chrome.action.onClicked.emit({ id: 1, active: true, url: ORIGIN + '/' });
  await waitFor(() => state.ports.length > before && state.ports[state.ports.length - 1].sent.some((m) => m.type === 'hello'));
  await waitFor(() => state.badges.get(1) === 'ON');
  await flush();
  return state.ports[state.ports.length - 1];
}

async function sendRequest(port, action, args, id = REQ1, timeout = 3000) {
  const count = port.sent.filter((m) => m.type === 'response').length;
  port._receive({ v: 1, type: 'request', id, action, args });
  await waitFor(() => port.sent.filter((m) => m.type === 'response').length > count, timeout);
  return port.sent.filter((m) => m.type === 'response').at(-1);
}

if (scenario === 'authorize_inspect_revoke') {
  const port = await authorizeTab1();
  assert.equal(port.name, 'com.tkydive.companion');
  assert.deepEqual(port.sent[0], { v: 1, type: 'hello', extensionId: EXT_ID });
  assert.equal(state.badges.get(1), 'ON');
  assert.equal(state.titles.get(1).includes('authorized'), true);

  const response = await sendRequest(port, 'inspect', {});
  assert.equal(response.ok, true);
  assert.equal(response.id, REQ1);
  assert.equal(response.result.title, 'Home');
  assert.equal(response.result.url, ORIGIN + '/page');
  assert.equal(JSON.stringify(response).includes('secret'), false);
  assert.deepEqual(response.result.links, [
    { name: 'Page Two', url: ORIGIN + '/page2' },
    { name: 'JS', url: null },
  ]);
  assert.deepEqual(response.result.buttons, ['Submit']);
  assert.equal(state.scriptCalls.length, 1);
  assert.equal(state.scriptCalls[0].funcName, 'inspectPage');

  chrome.action.onClicked.emit({ id: 1, active: true, url: ORIGIN + '/' });
  await waitFor(() => port.disconnected);
  await waitFor(() => state.badges.get(1) === '');
  port._receive({ v: 1, type: 'request', id: REQ2, action: 'inspect', args: {} });
  await flush();
  assert.equal(port.sent.filter((m) => m.type === 'response').length, 1);
  assert.equal(state.ports.length, 1);
  console.log(JSON.stringify({ ok: true, scenario }));
} else if (scenario === 'tab_lifecycle') {
  let port = await authorizeTab1();
  chrome.tabs.onActivated.emit({ tabId: 2 });
  await waitFor(() => port.disconnected);
  await waitFor(() => state.badges.get(1) === '');

  port = await authorizeTab1();
  chrome.tabs.onRemoved.emit(1);
  await waitFor(() => port.disconnected);

  port = await authorizeTab1();
  chrome.tabs.onUpdated.emit(1, { url: 'https://evil.example/x', status: 'loading' }, { id: 1, active: true, url: 'https://evil.example/x' });
  await waitFor(() => port.disconnected);

  port = await authorizeTab1();
  chrome.tabs.onUpdated.emit(1, { url: ORIGIN + '/next', status: 'loading' }, { id: 1, active: true, url: ORIGIN + '/next' });
  await flush();
  assert.equal(port.disconnected, false);
  assert.equal(state.badges.get(1), 'ON');
  let response = await sendRequest(port, 'inspect', {});
  assert.equal(response.ok, true);
  chrome.tabs.onUpdated.emit(1, { status: 'complete' }, { id: 1, active: true, url: ORIGIN + '/next' });
  await flush();
  assert.equal(port.disconnected, false);
  response = await sendRequest(port, 'inspect', {}, REQ2);
  assert.equal(response.ok, true);
  console.log(JSON.stringify({ ok: true, scenario }));
} else if (scenario === 'unauthorized_and_malformed') {
  const port = await authorizeTab1();
  let response = await sendRequest(port, 'eval', { code: '1' });
  assert.equal(response.ok, false);
  assert.equal(response.error.type, 'ValidationError');
  assert.equal(state.scriptCalls.length, 0);
  assert.equal(port.disconnected, false);

  response = await sendRequest(port, 'inspect', { extra: 1 }, REQ2);
  assert.equal(response.ok, false);
  assert.equal(response.error.type, 'ValidationError');
  assert.equal(state.scriptCalls.length, 0);
  assert.equal(port.disconnected, false);

  port._receive({ v: 1, type: 'request', id: 'bad', action: 'inspect', args: {} });
  await waitFor(() => port.disconnected);
  assert.equal(state.badges.get(1), '');
  console.log(JSON.stringify({ ok: true, scenario }));
} else if (scenario === 'pending_invalidated_on_revoke') {
  const port = await authorizeTab1();
  state.executeHandler = () => new Promise((resolve) => { state.pendingResolve = resolve; });
  port._receive({ v: 1, type: 'request', id: REQ1, action: 'inspect', args: {} });
  await waitFor(() => state.pendingResolve !== null);
  assert.equal(port.sent.filter((m) => m.type === 'response').length, 0);
  chrome.action.onClicked.emit({ id: 1, active: true, url: ORIGIN + '/' });
  await waitFor(() => port.disconnected);
  state.pendingResolve({ title: 'Late', url: ORIGIN + '/', links: [], buttons: [], truncated: false });
  await flush(10);
  assert.equal(port.sent.filter((m) => m.type === 'response').length, 0);
  assert.equal(state.badges.get(1), '');
  console.log(JSON.stringify({ ok: true, scenario }));
} else if (scenario === 'native_disconnect_and_reconnect') {
  let port = await authorizeTab1();
  port._hostDisconnect();
  await waitFor(() => port.disconnected);
  await waitFor(() => state.badges.get(1) === '!');
  assert.equal(state.titles.get(1).includes('unavailable'), true);

  state.helloMode = 'disconnect';
  chrome.action.onClicked.emit({ id: 1, active: true, url: ORIGIN + '/' });
  await waitFor(() => state.ports.length === 2);
  await waitFor(() => state.ports[1].disconnected);
  await waitFor(() => state.badges.get(1) === '!');

  state.helloMode = 'ok';
  state.connectMode = 'fail';
  chrome.action.onClicked.emit({ id: 1, active: true, url: ORIGIN + '/' });
  await flush(10);
  assert.equal(state.ports.length, 2);
  assert.equal(state.badges.get(1), '!');

  state.connectMode = 'ok';
  port = await authorizeTab1();
  assert.equal(state.ports.length, 3);
  const response = await sendRequest(port, 'inspect', {});
  assert.equal(response.ok, true);
  console.log(JSON.stringify({ ok: true, scenario }));
} else if (scenario === 'follow_scroll_wait') {
  const port = await authorizeTab1();
  let response = await sendRequest(port, 'scroll', { direction: 'down', steps: 2 });
  assert.equal(response.ok, true);
  assert.equal(response.result.url, ORIGIN + '/');
  assert.equal(response.result.scroll_y, 800);

  response = await sendRequest(port, 'follow', { name: 'Page Two' }, REQ2);
  assert.equal(response.ok, true);
  assert.equal(response.result.title, 'Page Two');
  assert.equal(response.result.url, ORIGIN + '/page2');
  assert.equal(response.result.navigated, true);
  assert.equal(JSON.stringify(response).includes('secret'), false);
  assert.equal(state.updateCalls.length, 1);
  assert.equal(state.updateCalls[0].props.url, ORIGIN + '/page2?secret=1#frag');

  state.executeHandler = async () => ({ error: 'CrossOriginLink' });
  response = await sendRequest(port, 'follow', { name: 'External' }, REQ1);
  assert.equal(response.ok, false);
  assert.equal(response.error.type, 'CrossOriginLink');
  assert.equal(state.updateCalls.length, 1);

  state.executeHandler = async () => ({ title: 'Home', url: ORIGIN + '/', found: false });
  response = await sendRequest(port, 'wait_text', { text: 'missing', timeout_s: 0.1 }, REQ2);
  assert.equal(response.ok, false);
  assert.equal(response.error.type, 'TimeoutError');

  state.executeHandler = () => new Promise(() => {});
  const started = Date.now();
  response = await sendRequest(port, 'wait_text', { text: 'never', timeout_s: 0.1 }, REQ1, 3000);
  assert.equal(response.ok, false);
  assert.equal(response.error.type, 'TimeoutError');
  assert.ok(Date.now() - started >= 350);
  console.log(JSON.stringify({ ok: true, scenario }));
} else {
  throw new Error('unknown scenario ' + scenario);
}
'''


def _run_node(tmp_path: Path, name: str, script: str, *args: str) -> subprocess.CompletedProcess:
    script_path = tmp_path / name
    script_path.write_text(script, encoding="utf-8")
    return subprocess.run(
        [NODE, str(script_path), *args],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _extension_copy(tmp_path: Path) -> Path:
    target = tmp_path / "extension_copy"
    target.mkdir(exist_ok=True)
    (target / "package.json").write_text('{"type":"module","private":true}', encoding="utf-8")
    shutil.copyfile(EXTENSION_DIR / "background.js", target / "background.js")
    shutil.copyfile(EXTENSION_DIR / "dom.js", target / "dom.js")
    return target


def test_dom_functions_with_fake_dom(tmp_path):
    copy = _extension_copy(tmp_path)
    proc = _run_node(tmp_path, "dom_harness.mjs", DOM_HARNESS, str(copy / "dom.js"))
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert json.loads(proc.stdout.strip())["ok"] is True


@pytest.mark.parametrize(
    "scenario",
    [
        "authorize_inspect_revoke",
        "tab_lifecycle",
        "unauthorized_and_malformed",
        "pending_invalidated_on_revoke",
        "native_disconnect_and_reconnect",
        "follow_scroll_wait",
    ],
)
def test_background_with_mock_chrome(tmp_path, scenario):
    copy = _extension_copy(tmp_path)
    proc = _run_node(
        tmp_path,
        f"background_{scenario}.mjs",
        BACKGROUND_HARNESS,
        str(copy / "background.js"),
        scenario,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["scenario"] == scenario
