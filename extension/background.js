// tkydive Companion MV3 service worker.
// Only activeTab + scripting + nativeMessaging are used. Authorization is
// per-tab, in-memory, and fails closed when the tab changes, closes, navigates
// cross-origin, the native port disconnects, or the user clicks the icon again.

import {
  inspectPage,
  resolveFollowLink,
  scrollPage,
  waitForVisibleText,
  cleanText,
  sanitizeUrl,
  originOf,
  LIMITS,
} from './dom.js';

const NATIVE_HOST = 'com.tkydive.companion';
const PROTOCOL_VERSION = 1;
const EXTENSION_ID_RE = /^[a-p]{32}$/;
const REQUEST_ID_RE = /^[0-9a-f]{32}$/;
const MAX_TEXT_CHARS = 200;
const MAX_TITLE_CHARS = 200;
const MAX_NAME_CHARS = 200;
const MAX_LINKS = 30;
const MAX_BUTTONS = 30;
const MAX_SCROLL_STEPS = 3;
const MIN_WAIT_TIMEOUT_S = 0.1;
const MAX_WAIT_TIMEOUT_S = 5.0;
const HELLO_TIMEOUT_MS = 3000;
const INSPECT_TIMEOUT_MS = 2000;
const SCROLL_TIMEOUT_MS = 2000;
const FOLLOW_SCRIPT_TIMEOUT_MS = 2000;
const FOLLOW_NAV_TIMEOUT_MS = 3500;
const FOLLOW_TIMEOUT_MS = 6000;
const WAIT_SCRIPT_GRACE_MS = 400;
const WAIT_OUTER_GRACE_MS = 900;

const DEFAULT_TITLE = 'tkydive Companion: click to authorize this tab';
const AUTHORIZED_TITLE = 'tkydive Companion: authorized for this tab (click to revoke)';
const ERROR_TITLE = 'tkydive Companion: unavailable (click to retry)';

const ACTION_ARGS = Object.freeze({
  inspect: Object.freeze([]),
  scroll: Object.freeze(['direction', 'steps']),
  wait_text: Object.freeze(['text', 'timeout_s']),
  follow: Object.freeze(['name']),
});

const PAGE_ERROR_MESSAGES = Object.freeze({
  ValidationError: 'invalid page operation arguments',
  InvalidPage: 'page is not an accessible http/https page',
  PageTooLarge: 'page has too many links to follow safely',
  LinkNotFound: 'no visible link with that exact name',
  AmbiguousLink: 'multiple visible links have that exact name',
  DownloadBlocked: 'download links are not allowed',
  InvalidLink: 'link target is not an allowed same-origin http/https link',
  CrossOriginLink: 'link target is outside the authorized origin',
  ScriptError: 'page script failed',
});

let auth = null;
let nativePort = null;
let portReady = null;
let generationCounter = 0;
const pending = new Map();

function makeError(type, message) {
  const safeType =
    typeof type === 'string' && /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(type)
      ? type
      : 'CompanionError';
  return {
    __companionError: true,
    type: safeType,
    message: cleanText(message, 300) || 'companion error',
  };
}

function isCompanionError(error) {
  return Boolean(error) && typeof error === 'object' && error.__companionError === true;
}

function toErrorPayload(error) {
  if (isCompanionError(error)) {
    return {
      type: error.type,
      message: cleanText(error.message, 300) || 'companion error',
    };
  }
  return { type: 'CompanionError', message: 'companion action failed' };
}

function pageError(type) {
  if (typeof type === 'string' && Object.prototype.hasOwnProperty.call(PAGE_ERROR_MESSAGES, type)) {
    return makeError(type, PAGE_ERROR_MESSAGES[type]);
  }
  return makeError('ScriptError', 'page script failed');
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasExactKeys(object, keys) {
  if (!isPlainObject(object)) return false;
  const own = Object.keys(object);
  if (own.length !== keys.length) return false;
  return keys.every((key) => Object.prototype.hasOwnProperty.call(object, key));
}

function hasControlChars(value) {
  return /[\u0000-\u001f\u007f]/.test(value);
}

function isValidText(value) {
  return (
    typeof value === 'string' &&
    value.trim().length > 0 &&
    value.length <= MAX_TEXT_CHARS &&
    !hasControlChars(value)
  );
}

function httpOrigin(value) {
  if (typeof value !== 'string' || !value) return '';
  const origin = originOf(value);
  if (!origin) return '';
  try {
    const parsed = new URL(value);
    if (parsed.username || parsed.password) return '';
  } catch (error) {
    return '';
  }
  return origin;
}

function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function setBadge(tabId, text, color, title) {
  try {
    await chrome.action.setBadgeBackgroundColor({ tabId, color });
  } catch (error) {
    // Badge APIs are best effort.
  }
  try {
    await chrome.action.setBadgeText({ tabId, text });
  } catch (error) {
    // Badge APIs are best effort.
  }
  try {
    await chrome.action.setTitle({ tabId, title });
  } catch (error) {
    // Badge APIs are best effort.
  }
}

async function setErrorBadge(tabId) {
  await setBadge(tabId, '!', '#cf222e', ERROR_TITLE);
}

async function resetBadges() {
  try {
    await chrome.action.setBadgeText({ text: '' });
  } catch (error) {
    // Ignore.
  }
  try {
    await chrome.action.setTitle({ title: DEFAULT_TITLE });
  } catch (error) {
    // Ignore.
  }
  try {
    const tabs = await chrome.tabs.query({});
    for (const tab of tabs || []) {
      if (tab && Number.isInteger(tab.id)) {
        try {
          await chrome.action.setBadgeText({ tabId: tab.id, text: '' });
        } catch (error) {
          // Ignore.
        }
        try {
          await chrome.action.setTitle({ tabId: tab.id, title: DEFAULT_TITLE });
        } catch (error) {
          // Ignore.
        }
      }
    }
  } catch (error) {
    // Ignore.
  }
}

void resetBadges();

async function revoke(reason) {
  const current = auth;
  const oldPort = nativePort;
  const ready = portReady;
  if (!current && !oldPort && !ready) return;
  auth = null;
  nativePort = null;
  portReady = null;
  generationCounter += 1;
  if (ready) {
    ready.settle(ready.deferred.reject, makeError('NotAuthorized', 'authorization revoked'));
  }
  for (const [id, entry] of Array.from(pending.entries())) {
    pending.delete(id);
    try {
      entry.cancel();
    } catch (error) {
      // Ignore cancellation errors.
    }
  }
  if (current) {
    await setBadge(current.tabId, '', '#1a7f37', DEFAULT_TITLE);
  }
  if (oldPort) {
    try {
      oldPort.disconnect();
    } catch (error) {
      // Ignore disconnect errors.
    }
  }
}

function openNativePort(generation) {
  const deferred = makeDeferred();
  let settled = false;
  let timer = null;
  const settle = (fn, value) => {
    if (settled) return;
    settled = true;
    if (timer !== null) clearTimeout(timer);
    fn(value);
  };
  let port;
  try {
    if (!EXTENSION_ID_RE.test(chrome.runtime.id || '')) {
      return Promise.reject(makeError('BridgeUnavailable', 'extension id is unavailable'));
    }
    port = chrome.runtime.connectNative(NATIVE_HOST);
  } catch (error) {
    return Promise.reject(makeError('BridgeUnavailable', 'native messaging is unavailable'));
  }
  nativePort = port;
  portReady = { generation, deferred, settle };
  timer = setTimeout(() => {
    settle(deferred.reject, makeError('BridgeUnavailable', 'native host did not become ready'));
    if (nativePort === port) {
      nativePort = null;
      portReady = null;
      try {
        port.disconnect();
      } catch (error) {
        // Ignore.
      }
    }
  }, HELLO_TIMEOUT_MS);
  port.onMessage.addListener((message) => {
    handleNativeMessage(port, generation, message);
  });
  port.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    const wasReady = settled;
    if (nativePort === port) {
      nativePort = null;
      portReady = null;
    }
    settle(deferred.reject, makeError('BridgeUnavailable', 'native host disconnected'));
    if (wasReady && auth && auth.generation === generation) {
      const tabId = auth.tabId;
      void revoke('bridge_disconnected').then(() => setErrorBadge(tabId));
    }
  });
  try {
    port.postMessage({
      v: PROTOCOL_VERSION,
      type: 'hello',
      extensionId: chrome.runtime.id,
    });
  } catch (error) {
    settle(deferred.reject, makeError('BridgeUnavailable', 'native messaging is unavailable'));
    if (nativePort === port) {
      nativePort = null;
      portReady = null;
    }
    try {
      port.disconnect();
    } catch (disconnectError) {
      // Ignore.
    }
  }
  return deferred.promise;
}

function handleNativeMessage(port, generation, message) {
  if (!port || port !== nativePort || !auth || auth.generation !== generation) return;
  if (!isPlainObject(message) || message.v !== PROTOCOL_VERSION || typeof message.type !== 'string') {
    void revoke('protocol_error');
    return;
  }
  if (message.type === 'hello_ok') {
    if (!hasExactKeys(message, ['v', 'type'])) {
      void revoke('protocol_error');
      return;
    }
    if (portReady && portReady.generation === generation && nativePort === port) {
      const ready = portReady;
      portReady = null;
      ready.settle(ready.deferred.resolve, true);
    }
    return;
  }
  if (portReady !== null) {
    void revoke('protocol_error');
    return;
  }
  if (message.type === 'request') {
    void handleRequest(port, generation, message);
    return;
  }
  if (message.type === 'cancel') {
    handleCancel(message);
    return;
  }
  if (message.type === 'closed') {
    if (!hasExactKeys(message, ['v', 'type'])) {
      void revoke('protocol_error');
      return;
    }
    void revoke('bridge_closed');
    return;
  }
  void revoke('protocol_error');
}

function handleCancel(message) {
  if (!hasExactKeys(message, ['v', 'type', 'id']) || typeof message.id !== 'string' || !REQUEST_ID_RE.test(message.id)) {
    void revoke('protocol_error');
    return;
  }
  const entry = pending.get(message.id);
  if (entry) {
    pending.delete(message.id);
    try {
      entry.cancel();
    } catch (error) {
      // Ignore.
    }
  }
}

function validateNativeRequest(message) {
  if (!hasExactKeys(message, ['v', 'type', 'id', 'action', 'args'])) {
    return { kind: 'protocol' };
  }
  if (
    message.v !== PROTOCOL_VERSION ||
    message.type !== 'request' ||
    typeof message.id !== 'string' ||
    !REQUEST_ID_RE.test(message.id)
  ) {
    return { kind: 'protocol' };
  }
  const action = message.action;
  if (typeof action !== 'string' || !Object.prototype.hasOwnProperty.call(ACTION_ARGS, action)) {
    return { kind: 'validation', id: message.id };
  }
  const args = message.args;
  if (!isPlainObject(args)) return { kind: 'validation', id: message.id };
  const allowed = ACTION_ARGS[action];
  if (Object.keys(args).some((key) => !allowed.includes(key))) {
    return { kind: 'validation', id: message.id };
  }
  if (action === 'inspect') {
    if (Object.keys(args).length !== 0) return { kind: 'validation', id: message.id };
    return { kind: 'ok', id: message.id, action, args: {} };
  }
  if (action === 'scroll') {
    if (args.direction !== 'up' && args.direction !== 'down') {
      return { kind: 'validation', id: message.id };
    }
    if (!Number.isInteger(args.steps) || args.steps < 1 || args.steps > MAX_SCROLL_STEPS) {
      return { kind: 'validation', id: message.id };
    }
    return {
      kind: 'ok',
      id: message.id,
      action,
      args: { direction: args.direction, steps: args.steps },
    };
  }
  if (action === 'wait_text') {
    if (!isValidText(args.text)) return { kind: 'validation', id: message.id };
    const timeout = args.timeout_s;
    if (
      typeof timeout !== 'number' ||
      !Number.isFinite(timeout) ||
      timeout < MIN_WAIT_TIMEOUT_S ||
      timeout > MAX_WAIT_TIMEOUT_S
    ) {
      return { kind: 'validation', id: message.id };
    }
    return { kind: 'ok', id: message.id, action, args: { text: args.text, timeout_s: timeout } };
  }
  if (!isValidText(args.name)) return { kind: 'validation', id: message.id };
  return { kind: 'ok', id: message.id, action, args: { name: args.name } };
}

function actionTimeoutMs(action, args) {
  if (action === 'inspect') return INSPECT_TIMEOUT_MS;
  if (action === 'scroll') return SCROLL_TIMEOUT_MS;
  if (action === 'follow') return FOLLOW_TIMEOUT_MS;
  return Math.round(args.timeout_s * 1000) + WAIT_OUTER_GRACE_MS;
}

async function isTabStillAuthorized(expected) {
  if (!expected || !auth || auth.generation !== expected.generation) return false;
  let tab;
  try {
    tab = await chrome.tabs.get(expected.tabId);
  } catch (error) {
    return false;
  }
  if (!tab) return false;
  if (tab.active === false) return false;
  const origin = httpOrigin(tab.url);
  return origin !== '' && origin === expected.origin;
}

async function getAuthorizedTab() {
  if (!auth) return null;
  const expected = auth;
  const ok = await isTabStillAuthorized(expected);
  if (!ok) return null;
  if (!auth || auth.generation !== expected.generation) return null;
  try {
    return await chrome.tabs.get(expected.tabId);
  } catch (error) {
    return null;
  }
}

async function ensureSameOrigin(url, generation) {
  if (!auth || auth.generation !== generation) {
    throw makeError('NotAuthorized', 'authorization revoked');
  }
  const origin = httpOrigin(url);
  if (!origin) {
    throw makeError('NotAuthorized', 'tab is no longer an http/https page');
  }
  if (origin !== auth.origin) {
    await revoke('cross_origin_navigation');
    throw makeError('CrossOriginNavigation', 'page left the authorized origin');
  }
}

async function execPage(tabId, func, args, timeoutMs, signal) {
  if (signal && signal.aborted) {
    throw makeError('Cancelled', 'request cancelled');
  }
  let timer = null;
  let abortHandler = null;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(makeError('TimeoutError', 'page operation timed out')),
      timeoutMs
    );
  });
  const abortPromise = new Promise((_, reject) => {
    if (signal) {
      abortHandler = () => reject(makeError('Cancelled', 'request cancelled'));
      if (signal.aborted) abortHandler();
      else signal.addEventListener('abort', abortHandler, { once: true });
    }
  });
  try {
    const result = await Promise.race([
      chrome.scripting.executeScript({ target: { tabId }, func, args }),
      timeoutPromise,
      abortPromise,
    ]);
    if (signal && signal.aborted) {
      throw makeError('Cancelled', 'request cancelled');
    }
    if (!Array.isArray(result) || result.length === 0) {
      throw makeError('ScriptError', 'page script returned no result');
    }
    const first = result[0];
    if (!first || typeof first !== 'object' || !Object.prototype.hasOwnProperty.call(first, 'result')) {
      throw makeError('ScriptError', 'page script returned no result');
    }
    return first.result;
  } catch (error) {
    if (isCompanionError(error)) throw error;
    if (signal && signal.aborted) throw makeError('Cancelled', 'request cancelled');
    throw makeError('ScriptError', 'page script failed');
  } finally {
    if (timer !== null) clearTimeout(timer);
    if (signal && abortHandler) signal.removeEventListener('abort', abortHandler);
  }
}

function sanitizeLinks(rawLinks) {
  if (!Array.isArray(rawLinks)) return [];
  const links = [];
  for (const item of rawLinks.slice(0, MAX_LINKS)) {
    if (!isPlainObject(item)) continue;
    const name = cleanText(item.name, MAX_NAME_CHARS);
    const url = typeof item.url === 'string' ? sanitizeUrl(item.url) : '';
    if (!name && !url) continue;
    links.push({ name: name || url, url: url || null });
  }
  return links;
}

function sanitizeButtons(rawButtons) {
  if (!Array.isArray(rawButtons)) return [];
  const buttons = [];
  for (const item of rawButtons.slice(0, MAX_BUTTONS)) {
    if (typeof item !== 'string') continue;
    const name = cleanText(item, MAX_NAME_CHARS);
    if (name) buttons.push(name);
  }
  return buttons;
}

function toNonNegativeInt(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return 0;
  return Math.min(Math.floor(value), 1_000_000_000);
}

function waitForTabNavigation(tabId, expectedOrigin, timeoutMs, signal) {
  let listener = null;
  let timer = null;
  let abortHandler = null;
  let done = false;
  let resolvePromise = null;
  let rejectPromise = null;
  const cleanup = () => {
    if (listener) {
      try {
        chrome.tabs.onUpdated.removeListener(listener);
      } catch (error) {
        // Ignore.
      }
    }
    if (timer !== null) clearTimeout(timer);
    if (signal && abortHandler) {
      try {
        signal.removeEventListener('abort', abortHandler);
      } catch (error) {
        // Ignore.
      }
    }
  };
  const finish = (ok, value) => {
    if (done) return;
    done = true;
    cleanup();
    if (ok) resolvePromise(value);
    else rejectPromise(value);
  };
  const promise = new Promise((resolve, reject) => {
    resolvePromise = resolve;
    rejectPromise = reject;
    abortHandler = () => finish(false, makeError('Cancelled', 'request cancelled'));
    if (signal) {
      if (signal.aborted) {
        abortHandler();
        return;
      }
      signal.addEventListener('abort', abortHandler, { once: true });
    }
    timer = setTimeout(
      () => finish(false, makeError('TimeoutError', 'navigation did not complete in time')),
      timeoutMs
    );
    listener = (id, changeInfo) => {
      if (id !== tabId) return;
      if (changeInfo && typeof changeInfo.url === 'string') {
        const newOrigin = originOf(changeInfo.url);
        if (!newOrigin || newOrigin !== expectedOrigin) {
          finish(false, makeError('CrossOriginNavigation', 'navigation left the authorized origin'));
          return;
        }
      }
      if (changeInfo && changeInfo.status === 'complete') {
        Promise.resolve()
          .then(() => chrome.tabs.get(tabId))
          .then((current) => {
            const origin = originOf(current && current.url);
            if (!origin || origin !== expectedOrigin) {
              finish(false, makeError('CrossOriginNavigation', 'navigation left the authorized origin'));
              return;
            }
            finish(true, { tab: current });
          })
          .catch(() => {
            finish(false, makeError('NavigationError', 'unable to read tab after navigation'));
          });
      }
    };
    chrome.tabs.onUpdated.addListener(listener);
  });
  return {
    promise,
    cancel: () => finish(false, makeError('Cancelled', 'request cancelled')),
  };
}

async function runAction(action, args, generation, tab, signal) {
  if (action === 'inspect') {
    const raw = await execPage(
      tab.id,
      inspectPage,
      [{ limit: MAX_LINKS, scan: LIMITS.MAX_SCAN }],
      INSPECT_TIMEOUT_MS,
      signal
    );
    if (!isPlainObject(raw)) throw makeError('ScriptError', 'page returned an invalid result');
    const url = sanitizeUrl(raw.url);
    await ensureSameOrigin(url, generation);
    return {
      title: cleanText(raw.title, MAX_TITLE_CHARS),
      url,
      links: sanitizeLinks(raw.links),
      buttons: sanitizeButtons(raw.buttons),
      truncated: Boolean(raw.truncated),
    };
  }
  if (action === 'scroll') {
    const raw = await execPage(
      tab.id,
      scrollPage,
      [args.direction, args.steps],
      SCROLL_TIMEOUT_MS,
      signal
    );
    if (!isPlainObject(raw)) throw makeError('ScriptError', 'page returned an invalid result');
    if (raw.error) throw pageError(raw.error);
    const url = sanitizeUrl(raw.url);
    await ensureSameOrigin(url, generation);
    return {
      title: cleanText(raw.title, MAX_TITLE_CHARS),
      url,
      scroll_y: toNonNegativeInt(raw.scroll_y),
      at_top: Boolean(raw.at_top),
      at_bottom: Boolean(raw.at_bottom),
    };
  }
  if (action === 'wait_text') {
    const timeoutMs = Math.round(args.timeout_s * 1000);
    const raw = await execPage(
      tab.id,
      waitForVisibleText,
      [args.text, timeoutMs],
      timeoutMs + WAIT_SCRIPT_GRACE_MS,
      signal
    );
    if (!isPlainObject(raw)) throw makeError('ScriptError', 'page returned an invalid result');
    const url = sanitizeUrl(raw.url);
    await ensureSameOrigin(url, generation);
    if (raw.found !== true) {
      throw makeError('TimeoutError', 'text did not become visible before timeout');
    }
    return {
      title: cleanText(raw.title, MAX_TITLE_CHARS),
      url,
      found: true,
      timeout_s: args.timeout_s,
    };
  }
  if (action === 'follow') {
    const raw = await execPage(
      tab.id,
      resolveFollowLink,
      [args.name],
      FOLLOW_SCRIPT_TIMEOUT_MS,
      signal
    );
    if (!isPlainObject(raw)) throw makeError('ScriptError', 'page returned an invalid result');
    if (raw.error) throw pageError(raw.error);
    let target;
    try {
      target = new URL(typeof raw.url === 'string' ? raw.url : '');
    } catch (error) {
      throw makeError('InvalidLink', 'link target is not an allowed same-origin http/https link');
    }
    if (target.protocol !== 'http:' && target.protocol !== 'https:') {
      throw makeError('InvalidLink', 'link target is not an allowed same-origin http/https link');
    }
    if (!target.hostname || target.username || target.password) {
      throw makeError('InvalidLink', 'link target is not an allowed same-origin http/https link');
    }
    const expected = auth;
    if (!expected || expected.generation !== generation) {
      throw makeError('NotAuthorized', 'authorization revoked');
    }
    if (target.origin !== expected.origin) {
      throw makeError('CrossOriginLink', 'link target is outside the authorized origin');
    }
    const current = await getAuthorizedTab();
    if (!current || !auth || auth.generation !== generation) {
      throw makeError('NotAuthorized', 'authorization revoked');
    }
    const navigation = waitForTabNavigation(
      tab.id,
      expected.origin,
      FOLLOW_NAV_TIMEOUT_MS,
      signal
    );
    void navigation.promise.catch(() => {});
    try {
      await chrome.tabs.update(tab.id, { url: target.href });
    } catch (error) {
      navigation.cancel();
      throw makeError('NavigationError', 'navigation request failed');
    }
    if (signal && signal.aborted) {
      navigation.cancel();
      throw makeError('Cancelled', 'request cancelled');
    }
    const navigated = await navigation.promise;
    const finalUrl = sanitizeUrl(navigated.tab && navigated.tab.url);
    const finalOrigin = httpOrigin(finalUrl);
    if (!finalOrigin || finalOrigin !== expected.origin) {
      await revoke('cross_origin_navigation');
      throw makeError('CrossOriginNavigation', 'navigation left the authorized origin');
    }
    return {
      title: cleanText(navigated.tab && navigated.tab.title, MAX_TITLE_CHARS),
      url: finalUrl,
      navigated: true,
    };
  }
  throw makeError('ValidationError', 'invalid companion action');
}

function sendResponse(port, message) {
  try {
    port.postMessage(message);
  } catch (error) {
    // Port already closed.
  }
}

async function handleRequest(port, generation, message) {
  const parsed = validateNativeRequest(message);
  if (parsed.kind === 'protocol') {
    void revoke('protocol_error');
    return;
  }
  if (parsed.kind === 'validation') {
    if (auth && auth.generation === generation && nativePort === port) {
      sendResponse(port, {
        v: PROTOCOL_VERSION,
        type: 'response',
        id: parsed.id,
        ok: false,
        error: toErrorPayload(makeError('ValidationError', 'invalid companion request')),
      });
    }
    return;
  }
  if (pending.has(parsed.id)) {
    void revoke('protocol_error');
    return;
  }
  if (!auth || auth.generation !== generation || nativePort !== port) return;
  const controller = new AbortController();
  const entry = { generation, cancel: () => controller.abort() };
  pending.set(parsed.id, entry);
  let timer = null;
  try {
    const tab = await getAuthorizedTab();
    if (!tab) {
      if (auth && auth.generation === generation) await revoke('tab_changed');
      return;
    }
    if (controller.signal.aborted) return;
    const timeoutMs = actionTimeoutMs(parsed.action, parsed.args);
    const timeoutPromise = new Promise((_, reject) => {
      timer = setTimeout(
        () => reject(makeError('TimeoutError', 'page operation timed out')),
        timeoutMs
      );
    });
    const abortPromise = new Promise((_, reject) => {
      if (controller.signal.aborted) {
        reject(makeError('Cancelled', 'request cancelled'));
        return;
      }
      controller.signal.addEventListener(
        'abort',
        () => reject(makeError('Cancelled', 'request cancelled')),
        { once: true }
      );
    });
    const result = await Promise.race([
      runAction(parsed.action, parsed.args, generation, tab, controller.signal),
      timeoutPromise,
      abortPromise,
    ]);
    if (controller.signal.aborted || !auth || auth.generation !== generation || nativePort !== port) {
      return;
    }
    sendResponse(port, {
      v: PROTOCOL_VERSION,
      type: 'response',
      id: parsed.id,
      ok: true,
      result,
    });
  } catch (error) {
    if (controller.signal.aborted || !auth || auth.generation !== generation || nativePort !== port) {
      return;
    }
    sendResponse(port, {
      v: PROTOCOL_VERSION,
      type: 'response',
      id: parsed.id,
      ok: false,
      error: toErrorPayload(error),
    });
  } finally {
    if (timer !== null) clearTimeout(timer);
    if (pending.get(parsed.id) === entry) pending.delete(parsed.id);
  }
}

async function onActionClicked(tab) {
  if (!tab || !Number.isInteger(tab.id)) return;
  if (auth && auth.tabId === tab.id) {
    await revoke('user');
    return;
  }
  if (auth) await revoke('tab_changed');
  const origin = httpOrigin(tab.url);
  if (!origin) {
    await setErrorBadge(tab.id);
    return;
  }
  const generation = ++generationCounter;
  auth = { tabId: tab.id, origin, generation };
  await setBadge(tab.id, 'ON', '#1a7f37', AUTHORIZED_TITLE);
  try {
    await openNativePort(generation);
  } catch (error) {
    if (generationCounter === generation) {
      await revoke('bridge_unavailable');
      await setErrorBadge(tab.id);
    }
  }
}

chrome.action.onClicked.addListener((tab) => {
  void onActionClicked(tab).catch(() => {});
});

chrome.tabs.onActivated.addListener((info) => {
  if (auth && info && info.tabId !== auth.tabId) {
    void revoke('tab_switched');
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (auth && tabId === auth.tabId) {
    void revoke('tab_closed');
  }
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (!auth || auth.tabId !== tabId) return;
  const current = auth;
  if (changeInfo && typeof changeInfo.url === 'string') {
    const origin = httpOrigin(changeInfo.url);
    if (!origin || origin !== current.origin) {
      void revoke('cross_origin_navigation');
      return;
    }
  }
  if (changeInfo && changeInfo.status === 'complete') {
    void (async () => {
      const ok = await isTabStillAuthorized(current);
      if (!ok && auth && auth.generation === current.generation) {
        void revoke('cross_origin_navigation');
      }
    })();
  }
});
