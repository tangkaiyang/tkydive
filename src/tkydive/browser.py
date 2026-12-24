"""Dedicated Edge browser fast path for tkydive.

The browser path is an independent MCP tool surface (``tkydive.browser``) that
is registered only when real execution is enabled, the fake desktop is off,
``tkydive.browser.enabled`` is true and Playwright is installed. It launches
its own visible Edge with a fresh temporary profile/context on first use
(never the user's normal browser profile, no debug port) and only operates on
pages it created itself.

The surface is deliberately narrow: open/tabs/switch/inspect/follow/back/
wait_text/scroll plus optional click/fill gated by ``browser.allow_interaction``
and bounded fail-fast ``batch`` execution. When ``allow_interaction`` is true a
single non-batched ``diagram_add_child`` action is additionally available for
the Xmind mind-map-maker page; it targets one unique visible exact topic text,
performs one click and one Tab press without retries, and verifies the write by
node count. There is no generic JavaScript, selector, command execution,
arbitrary click, form submission, download or deletion. Page content is
untrusted data and is never interpreted as instructions.
"""

from __future__ import annotations

import asyncio
import importlib.util
import math
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from tkydive.models import (
    MAX_TARGET_TEXT_LENGTH,
    MAX_TEXT_LENGTH,
    MAX_URL_LENGTH,
    _validate_open_url,
)
from universal_computer.config import TkydiveBrowserConfig
from universal_computer.logging import get_logger

logger = get_logger("tkydive.browser")

BROWSER_TOOL_NAME = "tkydive.browser"
BROWSER_ACTIONS = (
    "open",
    "tabs",
    "switch",
    "inspect",
    "follow",
    "back",
    "wait_text",
    "scroll",
    "click",
    "fill",
    "diagram_add_child",
    "batch",
)
_ACTION_KEYS: dict[str, frozenset[str]] = {
    "open": frozenset({"action", "url", "new_tab"}),
    "tabs": frozenset({"action"}),
    "switch": frozenset({"action", "tab_id"}),
    "inspect": frozenset({"action", "frame_url"}),
    "follow": frozenset({"action", "name"}),
    "back": frozenset({"action"}),
    "wait_text": frozenset({"action", "text", "timeout_s", "frame_url"}),
    "scroll": frozenset({"action", "dy"}),
    "click": frozenset({"action", "name", "frame_url"}),
    "fill": frozenset({"action", "name", "text"}),
    "diagram_add_child": frozenset({"action", "frame_url", "name"}),
    "batch": frozenset({"action", "steps"}),
}
_TAB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_WAIT_TIMEOUT_S = 30.0
_MAX_BATCH_STEPS = 20
_MAX_SCROLL_DY = 2000
_DEFAULT_INSPECT_LIMIT = 40
_MAX_SCAN_ITEMS = 200
_MAX_TITLE_CHARS = 200
_MAX_NAME_CHARS = 120
_INITIAL_DOM_WAIT_MS = 200
_NAV_READY_MAX_WAIT_S = 4.0
_NAV_READY_POLL_INTERVAL_S = 0.1
_EVALUATE_TIMEOUT_S = 1.0
_MAX_FRAME_URLS = 20
_MAX_FRAME_SVG_TEXTS = 20
_MAX_SVG_TEXT_CHARS = 80
_CLICK_ROLE_SELECTORS = (
    ("link", 'button[role="link"]'),
    ("tab", 'h3[role="tab"][aria-controls]'),
)
_CLICK_TEXT_ANCHOR_SELECTOR = 'a.chart-action:not([href]):not([role])'
_DIAGRAM_EMBED_FRAME_URL = "https://app.xmind.com/xmind-embed-editor"
_DIAGRAM_PARENT_PAGE_URL = "https://xmind.com/tools/mind-map-maker"
_DIAGRAM_TOPIC_SELECTOR = 'svg foreignObject[data-view-type="text"]'
_DIAGRAM_READY_MAX_WAIT_S = 3.0
_DIAGRAM_STABLE_WINDOW_S = 0.15
_DIAGRAM_STABLE_POLL_S = 0.03
_DIAGRAM_RECT_TOLERANCE = 1.0
_DIAGRAM_TOOLBAR_LABELS = ("Subtopic", "子主题")
_DIAGRAM_TOOLBAR_REASONS = {
    "not_found": "no exact Subtopic or 子主题 toolbar label was found",
    "hidden": "the toolbar label is hidden",
    "disabled": "the toolbar label is disabled",
    "tooltip": "only a tooltip label was found",
    "canvas": "only a canvas topic label was found",
    "location": "the label is not in the editor toolbar",
    "not_ready": "the toolbar label is not ready",
}

_SENSITIVE_WORDS = frozenset(
    {
        "password",
        "passwd",
        "passcode",
        "pwd",
        "secret",
        "token",
        "apikey",
        "otp",
        "captcha",
        "pin",
        "cvv",
        "cvc",
        "ssn",
        "iban",
        "creditcard",
        "cardnumber",
        "email",
    }
)
_SENSITIVE_PHRASES = (
    "api key",
    "credit card",
    "card number",
    "one time code",
    "verification code",
    "security code",
    "social security",
    "bank account",
    "account number",
    "cc number",
    "cc csc",
    "cc exp",
    "cc name",
)
_SENSITIVE_CJK = (
    "密码",
    "口令",
    "验证码",
    "校验码",
    "令牌",
    "密钥",
    "私钥",
    "信用卡",
    "卡号",
    "安全码",
    "身份证",
    "银行卡",
    "邮箱",
)
_DANGEROUS_WORDS = frozenset(
    {
        "delete",
        "remove",
        "destroy",
        "erase",
        "wipe",
        "clear",
        "reset",
        "buy",
        "purchase",
        "order",
        "checkout",
        "pay",
        "payment",
        "donate",
        "subscribe",
        "send",
        "submit",
        "post",
        "publish",
        "share",
        "transfer",
        "withdraw",
        "logout",
        "unsubscribe",
        "deactivate",
    }
)
_DANGEROUS_PHRASES = ("sign out", "log out", "close account", "delete account", "place order", "buy now")
_DANGEROUS_CJK = (
    "删除",
    "移除",
    "清空",
    "重置",
    "购买",
    "支付",
    "付款",
    "下单",
    "结算",
    "发送",
    "提交",
    "发布",
    "分享",
    "转账",
    "提现",
    "注销",
    "退订",
)

# Internal, fixed page scripts. Callers can never supply JavaScript; these
# only read bounded, sanitized data and never click, type or submit anything.
_DOM_STATE_JS = r"""() => {
  const body = document.body;
  let text = '';
  if (body) {
    if (typeof body.innerText === 'string') {
      text = body.innerText;
    } else {
      text = body.textContent || '';
    }
  }
  const title = typeof document.title === 'string' ? document.title : '';
  const readyState = typeof document.readyState === 'string' ? document.readyState : '';
  return {
    title: title.slice(0, 500),
    hasBody: !!body,
    hasText: typeof text === 'string' && text.trim().length > 0,
    readyState: readyState
  };
}"""

_INSPECT_JS = r"""(options) => {
  const limit = Number(options && options.limit) || 0;
  const scan = Number(options && options.scan) || 0;
  const svgLimit = Number(options && options.svgLimit) || 0;
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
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
  const nameOf = (el) => {
    try {
      const aria = el.getAttribute && el.getAttribute('aria-label');
      if (aria && aria.trim()) return clean(aria);
      const text = el.innerText || el.textContent || '';
      if (text && text.trim()) return clean(text);
      const title = el.getAttribute && el.getAttribute('title');
      if (title && title.trim()) return clean(title);
      const img = el.querySelector && el.querySelector('img[alt]');
      if (img) {
        const alt = img.getAttribute('alt');
        if (alt && alt.trim()) return clean(alt);
      }
    } catch (e) {}
    return '';
  };
  const collect = (selector) => {
    const out = [];
    let nodes = [];
    try {
      nodes = document.querySelectorAll(selector);
    } catch (e) {
      return out;
    }
    const max = Math.min(nodes.length, scan);
    for (let i = 0; i < max && out.length < limit; i++) {
      const el = nodes[i];
      if (!isVisible(el)) continue;
      const name = nameOf(el);
      let href = null;
      try {
        if (el.hasAttribute && el.hasAttribute('href')) href = el.getAttribute('href') || '';
      } catch (e) {
        href = null;
      }
      if (!name && href === null) continue;
      out.push({name: name, href: href});
    }
    return out;
  };
  const isEditableOrInput = (el) => {
    const tags = ['INPUT', 'TEXTAREA', 'SELECT'];
    const isEditable = (node) => {
      try {
        if (!node) return false;
        if (node.isContentEditable) return true;
        const attr = node.getAttribute && node.getAttribute('contenteditable');
        if (attr !== null && attr !== undefined && String(attr).trim().toLowerCase() !== 'false') {
          return true;
        }
      } catch (e) {
        return true;
      }
      return false;
    };
    try {
      if (!el) return true;
      if (tags.indexOf((el.tagName || '').toUpperCase()) !== -1) return true;
      if (isEditable(el)) return true;
      if (el.querySelector && el.querySelector('input, textarea, select')) return true;
      const editables = el.querySelectorAll ? el.querySelectorAll('[contenteditable]') : [];
      for (let i = 0; i < editables.length; i++) {
        if (isEditable(editables[i])) return true;
      }
    } catch (e) {
      return true;
    }
    return false;
  };
  const visibleTextOf = (el) => {
    try {
      if (typeof el.innerText === 'string') return el.innerText;
      const children = el.children || [];
      let collected = '';
      let sawInnerText = false;
      for (let i = 0; i < children.length; i++) {
        const child = children[i];
        if (typeof child.innerText === 'string') {
          sawInnerText = true;
          collected += ' ' + child.innerText;
        }
      }
      if (sawInnerText) return collected;
      if ((el.tagName || '').toLowerCase() === 'text') return el.textContent || '';
      return '';
    } catch (e) {
      return '';
    }
  };
  const collectSvgTexts = () => {
    const out = [];
    if (svgLimit <= 0) return out;
    let nodes = [];
    try {
      nodes = document.querySelectorAll('svg text, svg foreignObject[data-view-type="text"]');
    } catch (e) {
      return out;
    }
    const max = Math.min(nodes.length, scan);
    for (let i = 0; i < max && out.length < svgLimit; i++) {
      const el = nodes[i];
      if (!isVisible(el)) continue;
      if (isEditableOrInput(el)) continue;
      const text = clean(visibleTextOf(el));
      if (!text) continue;
      out.push(text.slice(0, 200));
    }
    return out;
  };
  return {
    links: collect('a[href], [role="link"]'),
    buttons: collect('button, [role="button"], input[type="button"], input[type="submit"], input[type="reset"], h3[role="tab"][aria-controls], a.chart-action:not([href]):not([role])'),
    svgTexts: collectSvgTexts()
  };
}"""


_SCROLL_JS = r"""(dy) => {
  const before = typeof window.scrollY === 'number' ? window.scrollY : 0;
  window.scrollBy(0, dy);
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      resolve({before: before, after: window.scrollY});
    };
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(finish);
      setTimeout(finish, 50);
    } else {
      setTimeout(finish, 0);
    }
  });
}"""

_FIELD_CHECK_JS = r"""(el) => {
  const tag = (el.tagName || '').toUpperCase();
  const rawType = (el.getAttribute && el.getAttribute('type')) || '';
  const type = tag === 'INPUT' ? (rawType ? rawType.toLowerCase() : 'text') : '';
  const get = (attr) => {
    try {
      return (el.getAttribute && el.getAttribute(attr)) || '';
    } catch (e) {
      return '';
    }
  };
  let labels = '';
  try {
    if (el.labels && el.labels.length) {
      for (let i = 0; i < el.labels.length; i++) {
        labels += ' ' + (el.labels[i].innerText || el.labels[i].textContent || '');
      }
    }
  } catch (e) {}
  return {
    tag: tag,
    type: type,
    disabled: !!(el.disabled || get('aria-disabled') === 'true'),
    readOnly: !!(el.readOnly || get('aria-readonly') === 'true'),
    contentEditable: !!el.isContentEditable,
    hasSensitiveAttr: !!(el.hasAttribute && (el.hasAttribute('data-sensitive') || el.hasAttribute('data-private'))),
    name: get('name'),
    id: get('id'),
    placeholder: get('placeholder'),
    ariaLabel: get('aria-label'),
    autocomplete: get('autocomplete'),
    title: get('title'),
    labels: labels
  };
}"""

_BUTTON_CHECK_JS = r"""(el) => {
  const tag = (el.tagName || '').toUpperCase();
  const rawType = (el.getAttribute && el.getAttribute('type')) || '';
  const type = rawType.toLowerCase();
  const get = (attr) => {
    try {
      return (el.getAttribute && el.getAttribute(attr)) || '';
    } catch (e) {
      return '';
    }
  };
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
  const name = (() => {
    try {
      const aria = get('aria-label');
      if (aria && aria.trim()) return clean(aria);
      const text = typeof el.innerText === 'string'
        ? el.innerText
        : (el.textContent || '');
      if (text && text.trim()) return clean(text);
      const title = get('title');
      if (title && title.trim()) return clean(title);
      const img = el.querySelector && el.querySelector('img[alt]');
      if (img) {
        const alt = img.getAttribute('alt');
        if (alt && alt.trim()) return clean(alt);
      }
    } catch (e) {}
    return '';
  })();
  const disabled = (() => {
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 30) {
      try {
        if (cur.disabled === true || cur.inert === true) return true;
        if (cur.hasAttribute && (cur.hasAttribute('disabled') || cur.hasAttribute('inert'))) {
          return true;
        }
        const aria = String(
          (cur.getAttribute && cur.getAttribute('aria-disabled')) || ''
        ).trim().toLowerCase();
        if (aria === 'true') return true;
        const cls = typeof cur.className === 'string'
          ? cur.className
          : String((cur.getAttribute && cur.getAttribute('class')) || '');
        const tokens = cls.toLowerCase().split(/\s+/);
        if (
          tokens.indexOf('disabled') !== -1 ||
          tokens.indexOf('is-disabled') !== -1 ||
          tokens.indexOf('ui-state-disabled') !== -1
        ) {
          return true;
        }
      } catch (e) {
        return true;
      }
      cur = cur.parentElement;
      depth += 1;
    }
    return false;
  })();
  let hasForm = false;
  try {
    hasForm = !!(el.form || (el.closest && el.closest('form')));
  } catch (e) {}
  let hasTypeAttr = false;
  try {
    hasTypeAttr = !!(el.hasAttribute && el.hasAttribute('type'));
  } catch (e) {
    hasTypeAttr = true;
  }
  let hasFormAttr = false;
  try {
    hasFormAttr = !!(el.hasAttribute && el.hasAttribute('form'));
  } catch (e) {
    hasFormAttr = true;
  }
  const ariaLabel = clean(get('aria-label'));
  const visibleText = (() => {
    try {
      const text = typeof el.innerText === 'string'
        ? el.innerText
        : (el.textContent || '');
      return clean(text).slice(0, 200);
    } catch (e) {
      return '';
    }
  })();
  let formMatches = false;
  let formMethod = '';
  let formHasAction = false;
  let formHasTarget = false;
  let formInsideOpenDialog = false;
  try {
    const closestForm = (el.closest && el.closest('form')) || null;
    if (closestForm) {
      formMatches = el.form === closestForm;
      formMethod = String(closestForm.method || '');
      formHasAction = !!(
        closestForm.hasAttribute && closestForm.hasAttribute('action')
      );
      formHasTarget = !!(
        closestForm.hasAttribute && closestForm.hasAttribute('target')
      );
      const dialog = closestForm.closest
        ? closestForm.closest('dialog')
        : null;
      formInsideOpenDialog = !!(dialog && dialog.open === true);
    }
  } catch (e) {
    formMatches = false;
    formMethod = '';
    formHasAction = true;
    formHasTarget = true;
    formInsideOpenDialog = false;
  }
  let hasFormAttrs = false;
  try {
    hasFormAttrs = ['formaction', 'formmethod', 'formenctype', 'formtarget'].some(
      (attr) => el.hasAttribute(attr)
    );
  } catch (e) {
    hasFormAttrs = true;
  }
  let hasNavAttrs = false;
  try {
    hasNavAttrs = ['target', 'download', 'ping', 'hreflang', 'referrerpolicy'].some(
      (attr) => el.hasAttribute(attr)
    );
  } catch (e) {
    hasNavAttrs = true;
  }
  const hasHref = (() => {
    try {
      return !!(el.hasAttribute && el.hasAttribute('href'));
    } catch (e) {
      return true;
    }
  })();
  const hasChartActionClass = (() => {
    try {
      if (!el || !el.classList || typeof el.classList.contains !== 'function') return false;
      return el.classList.contains('chart-action') === true;
    } catch (e) {
      return false;
    }
  })();
  let baseHref = '';
  let baseTarget = '';
  try {
    const bases = document.querySelectorAll('base');
    for (let i = 0; i < bases.length; i++) {
      const node = bases[i];
      if (!baseHref && node.hasAttribute && node.hasAttribute('href')) {
        baseHref = String(node.getAttribute('href') || '').trim();
      }
      if (!baseTarget && node.hasAttribute && node.hasAttribute('target')) {
        baseTarget = String(node.getAttribute('target') || '').trim();
      }
    }
  } catch (e) {
    baseHref = '#unsafe';
  }
  let hrefUnsafe = false;
  if (tag === 'A' && hasHref) {
    try {
      const rawHref = get('href').trim();
      if (rawHref) {
        const resolved = new URL(rawHref, document.baseURI);
        const current = new URL(window.location.href);
        hrefUnsafe = (
          resolved.origin !== current.origin ||
          resolved.pathname !== current.pathname ||
          resolved.search !== current.search
        );
      }
    } catch (e) {
      hrefUnsafe = true;
    }
  }
  const role = get('role').trim().toLowerCase();
  const ariaControls = get('aria-controls').trim();
  return {
    tag: tag,
    type: type,
    role: role,
    name: name,
    hasHref: hasHref,
    hasChartActionClass: hasChartActionClass,
    href: get('href'),
    baseHref: baseHref,
    baseTarget: baseTarget,
    hrefUnsafe: hrefUnsafe,
    hasAriaControls: ariaControls.length > 0,
    hasForm: hasForm,
    hasTypeAttr: hasTypeAttr,
    hasFormAttr: hasFormAttr,
    ariaLabel: ariaLabel,
    visibleText: visibleText,
    formMatches: formMatches,
    formMethod: formMethod,
    formHasAction: formHasAction,
    formHasTarget: formHasTarget,
    formInsideOpenDialog: formInsideOpenDialog,
    disabled: disabled,
    hasFormAttrs: hasFormAttrs,
    hasNavAttrs: hasNavAttrs
  };
}"""

_DIAGRAM_COUNT_JS = r"""() => {
  try {
    const nodes = document.querySelectorAll('svg foreignObject[data-view-type="text"]');
    return { count: nodes.length };
  } catch (e) {
    return { count: -1 };
  }
}"""

_DIAGRAM_TOPIC_CHECK_JS = r"""(el) => {
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
  const isVisible = (node) => {
    try {
      if (!node || typeof node.getBoundingClientRect !== 'function') return false;
      const rect = node.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return false;
      const style = window.getComputedStyle(node);
      if (!style) return false;
      return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
    } catch (e) {
      return false;
    }
  };
  const isEditable = (node) => {
    try {
      if (!node) return false;
      if (node.isContentEditable) return true;
      const attr = node.getAttribute && node.getAttribute('contenteditable');
      if (attr !== null && attr !== undefined && String(attr).trim().toLowerCase() !== 'false') {
        return true;
      }
    } catch (e) {
      return true;
    }
    return false;
  };
  const blocked = (() => {
    const tags = ['INPUT', 'TEXTAREA', 'SELECT'];
    try {
      if (!el) return true;
      if (tags.indexOf((el.tagName || '').toUpperCase()) !== -1) return true;
      if (isEditable(el)) return true;
      if (el.querySelector && el.querySelector('input, textarea, select')) return true;
      const editables = el.querySelectorAll ? el.querySelectorAll('[contenteditable]') : [];
      for (let i = 0; i < editables.length; i++) {
        if (isEditable(editables[i])) return true;
      }
    } catch (e) {
      return true;
    }
    return false;
  })();
  let raw = '';
  try {
    if (typeof el.innerText === 'string') {
      raw = el.innerText;
    } else {
      const children = el.children || [];
      let collected = '';
      let sawInnerText = false;
      for (let i = 0; i < children.length; i++) {
        const child = children[i];
        if (typeof child.innerText === 'string') {
          sawInnerText = true;
          collected += ' ' + child.innerText;
        }
      }
      raw = sawInnerText ? collected : '';
    }
  } catch (e) {
    raw = '';
  }
  return {
    visible: isVisible(el),
    blocked: blocked,
    text: clean(raw).slice(0, 200)
  };
}"""

_DIAGRAM_FOCUS_JS = r"""(target) => {
  const clean = (value) => {
    if (typeof value !== 'string') return '';
    return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  };
  const rectOf = (el) => {
    try {
      if (!el || typeof el.getBoundingClientRect !== 'function') return null;
      const rect = el.getBoundingClientRect();
      if (!rect) return null;
      const round = (value) => Math.round(Number(value) * 10) / 10;
      return [round(rect.left), round(rect.top), round(rect.width), round(rect.height)];
    } catch (e) {
      return null;
    }
  };
  const active = document.activeElement;
  const tag = active && active.tagName ? String(active.tagName).toUpperCase() : '';
  let editing = false;
  try {
    if (active) {
      if (['INPUT', 'TEXTAREA', 'SELECT'].indexOf(tag) !== -1) editing = true;
      if (active.isContentEditable) editing = true;
      const attr = active.getAttribute && active.getAttribute('contenteditable');
      if (attr !== null && attr !== undefined && String(attr).trim().toLowerCase() !== 'false') {
        editing = true;
      }
      if (editing && tag === 'DIV' && attr === 'true') {
        const classAttr = active.getAttribute('class');
        const style = window.getComputedStyle(active);
        const rect = active.getBoundingClientRect();
        const text = typeof active.textContent === 'string' ? active.textContent : '';
        const interactiveChild = active.querySelector(
          'input, textarea, select, button, a, iframe, object, embed, summary, ' +
          'audio[controls], video[controls], [contenteditable], [tabindex], ' +
          '[role="button"], [role="link"], [role="textbox"], [role="searchbox"], ' +
          '[role="combobox"], [role="option"], [role="menuitem"], [role="checkbox"], ' +
          '[role="radio"], [role="switch"], [role="slider"], [role="spinbutton"]'
        );
        const hiddenBlankFocus = (
          (classAttr === null || String(classAttr).trim() === '') &&
          !!(active.closest && active.closest('div.sheet-viewer.active')) &&
          !!style &&
          style.opacity === '0' &&
          style.pointerEvents === 'none' &&
          text.replace(/\u200b/g, '').trim() === '' &&
          !interactiveChild &&
          !!rect &&
          rect.width > 0 &&
          rect.height > 0
        );
        if (hiddenBlankFocus) editing = false;
      }
    }
  } catch (e) {
    editing = true;
  }
  let sheet = null;
  let sheetActive = false;
  try {
    sheet = document.querySelector('div.sheet-viewer.active');
    sheetActive = !!sheet;
  } catch (e) {
    sheet = null;
    sheetActive = false;
  }
  let activeInSheet = false;
  try {
    activeInSheet = !!(
      sheet &&
      active &&
      active !== document.body &&
      active !== document.documentElement &&
      (active === sheet || (sheet.contains && sheet.contains(active)))
    );
  } catch (e) {
    activeInSheet = false;
  }
  let readyState = '';
  try {
    readyState = String(document.readyState || '');
  } catch (e) {
    readyState = '';
  }
  let fontsStatus = 'unsupported';
  try {
    fontsStatus = document.fonts ? String(document.fonts.status || '') : 'unsupported';
  } catch (e) {
    fontsStatus = 'error';
  }
  const wanted = clean(typeof target === 'string' ? target : '');
  let targetFound = false;
  let targetRect = null;
  if (sheetActive && wanted) {
    try {
      const nodes = sheet.querySelectorAll('svg foreignObject[data-view-type="text"]');
      for (let i = 0; i < nodes.length; i++) {
        const node = nodes[i];
        const rect = node.getBoundingClientRect();
        if (!rect || rect.width <= 0 || rect.height <= 0) continue;
        const style = window.getComputedStyle(node);
        if (
          !style ||
          style.display === 'none' ||
          style.visibility === 'hidden' ||
          style.opacity === '0'
        ) {
          continue;
        }
        const raw = typeof node.innerText === 'string'
          ? node.innerText
          : (node.textContent || '');
        if (clean(raw) !== wanted) continue;
        const found = rectOf(node);
        if (!found || found[2] <= 0 || found[3] <= 0) continue;
        targetFound = true;
        targetRect = found;
        break;
      }
    } catch (e) {
      targetFound = false;
      targetRect = null;
    }
  }
  const toolbar = (() => {
    // Xmind toolbar captions are span.text-desktop-caption.pointer-events-none
    // inside a parent div.flex.flex-col.items-center; the span itself must not
    // be required to receive pointer events.
    const labels = ['Subtopic', '子主题'];
    const result = {ready: false, reason: 'not_found', label: ''};
    let canvas = null;
    try {
      canvas = document.querySelector('div.sheet-viewer.active') ||
        document.querySelector('.sheet-viewer') ||
        document.querySelector('svg');
    } catch (e) {
      canvas = null;
    }
    let canvasRect = null;
    try {
      if (canvas && typeof canvas.getBoundingClientRect === 'function') {
        canvasRect = canvas.getBoundingClientRect();
      }
    } catch (e) {
      canvasRect = null;
    }
    const inTooltip = (node) => {
      let cur = node;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 30) {
        try {
          const role = String(
            (cur.getAttribute && cur.getAttribute('role')) || ''
          ).trim().toLowerCase();
          if (role === 'tooltip') return true;
          const cls = typeof cur.className === 'string'
            ? cur.className
            : String((cur.getAttribute && cur.getAttribute('class')) || '');
          const id = String(
            (cur.getAttribute && cur.getAttribute('id')) || ''
          );
          const lowerCls = cls.toLowerCase();
          const lowerId = id.toLowerCase();
          if (
            lowerCls
              .split(/\s+/)
              .filter((token) => token !== 'app-tooltip-content')
              .join(' ')
              .indexOf('tooltip') !== -1 ||
            lowerCls.indexOf('tippy') !== -1 ||
            lowerId.indexOf('tooltip') !== -1
          ) {
            return true;
          }
          if (cur.hasAttribute && cur.hasAttribute('data-tippy-root')) return true;
        } catch (e) {
          return true;
        }
        cur = cur.parentElement;
        depth += 1;
      }
      return false;
    };
    const isDisabled = (node) => {
      let cur = node;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 30) {
        try {
          if (cur.disabled === true) return true;
          if (cur.inert === true) return true;
          if (cur.hasAttribute && cur.hasAttribute('disabled')) return true;
          if (cur.hasAttribute && cur.hasAttribute('inert')) return true;
          const aria = String(
            (cur.getAttribute && cur.getAttribute('aria-disabled')) || ''
          ).trim().toLowerCase();
          if (aria === 'true') return true;
          const data = String(
            (cur.getAttribute && cur.getAttribute('data-disabled')) || ''
          ).trim().toLowerCase();
          if (data === 'true') return true;
          const cls = typeof cur.className === 'string'
            ? cur.className
            : String((cur.getAttribute && cur.getAttribute('class')) || '');
          const tokens = cls.toLowerCase().split(/\s+/);
          if (tokens.indexOf('disabled') !== -1 || tokens.indexOf('is-disabled') !== -1) {
            return true;
          }
        } catch (e) {
          return true;
        }
        cur = cur.parentElement;
        depth += 1;
      }
      return false;
    };
    const reallyVisible = (node) => {
      try {
        if (!node || typeof node.getBoundingClientRect !== 'function') return false;
        const rect = node.getBoundingClientRect();
        if (!rect || rect.width <= 0 || rect.height <= 0) return false;
        const viewportWidth = Number(
          window.innerWidth ||
          (document.documentElement && document.documentElement.clientWidth) ||
          0
        );
        const viewportHeight = Number(
          window.innerHeight ||
          (document.documentElement && document.documentElement.clientHeight) ||
          0
        );
        if (viewportWidth > 0 && (rect.right <= 0 || rect.left >= viewportWidth)) {
          return false;
        }
        if (viewportHeight > 0 && (rect.bottom <= 0 || rect.top >= viewportHeight)) {
          return false;
        }
        let cur = node;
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
          if (cur.hidden === true) return false;
          const ariaHidden = String(
            (cur.getAttribute && cur.getAttribute('aria-hidden')) || ''
          ).trim().toLowerCase();
          if (ariaHidden === 'true') return false;
          cur = cur.parentElement;
          depth += 1;
        }
        return true;
      } catch (e) {
        return false;
      }
    };
    const insideCanvas = (node) => {
      try {
        if (!node.closest) return true;
        if (node.closest('svg, foreignObject, .sheet-viewer')) return true;
        if (canvas && canvas.contains && canvas.contains(node)) return true;
      } catch (e) {
        return true;
      }
      return false;
    };
    let nodes = [];
    try {
      nodes = document.querySelectorAll('span.text-desktop-caption');
    } catch (e) {
      nodes = [];
    }
    let sawMatch = false;
    let sawTooltip = false;
    let sawCanvas = false;
    let sawHidden = false;
    let sawDisabled = false;
    let sawLocation = false;
    const max = Math.min(nodes.length, 200);
    for (let i = 0; i < max; i++) {
      const node = nodes[i];
      let text = '';
      try {
        text = clean(node.textContent || '');
      } catch (e) {
        text = '';
      }
      if (labels.indexOf(text) === -1) continue;
      sawMatch = true;
      if (inTooltip(node)) {
        sawTooltip = true;
        continue;
      }
      if (insideCanvas(node)) {
        sawCanvas = true;
        continue;
      }
      if (!reallyVisible(node)) {
        sawHidden = true;
        continue;
      }
      if (isDisabled(node)) {
        sawDisabled = true;
        continue;
      }
      let insideEditor = false;
      try {
        insideEditor = !!(node.closest && node.closest('.editor-container'));
      } catch (e) {
        insideEditor = false;
      }
      let aboveEditor = false;
      if (canvasRect) {
        try {
          const labelRect = node.getBoundingClientRect();
          aboveEditor = Boolean(labelRect) && labelRect.bottom <= canvasRect.top + 1;
        } catch (e) {
          aboveEditor = false;
        }
      }
      if (!insideEditor && !aboveEditor) {
        sawLocation = true;
        continue;
      }
      result.ready = true;
      result.reason = 'ready';
      result.label = text;
      return result;
    }
    if (!sawMatch) result.reason = 'not_found';
    else if (sawDisabled) result.reason = 'disabled';
    else if (sawHidden) result.reason = 'hidden';
    else if (sawTooltip) result.reason = 'tooltip';
    else if (sawCanvas) result.reason = 'canvas';
    else if (sawLocation) result.reason = 'location';
    else result.reason = 'not_found';
    return result;
  })();
  return {
    hasFocus: typeof document.hasFocus === 'function' ? !!document.hasFocus() : false,
    editing: editing,
    activeTag: tag,
    sheetActive: sheetActive,
    activeInSheet: activeInSheet,
    readyState: readyState,
    fontsStatus: fontsStatus,
    targetFound: targetFound,
    toolbarReady: toolbar.ready,
    toolbarReason: toolbar.reason,
    toolbarLabel: toolbar.label,
    activeRect: active ? rectOf(active) : null,
    targetRect: targetRect
  };
}"""


class BrowserValidationError(ValueError):
    """A safe, sanitized description of invalid browser arguments."""

    def __init__(self, message: str) -> None:
        self.message = str(message)
        super().__init__(self.message)


class BrowserOperationError(Exception):
    """A diagnosable browser failure that never echoes untrusted page data."""

    def __init__(self, kind: str, message: str, **extra: Any) -> None:
        self.kind = kind
        self.message = str(message)[:300]
        self.extra = extra
        super().__init__(self.message)

    def to_payload(self) -> dict:
        payload: dict[str, Any] = {
            "ok": False,
            "error": {"type": self.kind, "message": self.message},
        }
        payload.update(self.extra)
        return payload


def playwright_available() -> bool:
    try:
        return importlib.util.find_spec("playwright") is not None
    except Exception:  # noqa: BLE001 - broken optional install
        return False


def browser_tool_enabled(config: Any) -> bool:
    """Whether the browser tool should be registered for this configuration."""
    tk = getattr(config, "tkydive", None)
    if tk is None:
        return False
    browser = getattr(tk, "browser", None)
    if browser is None or not bool(getattr(browser, "enabled", False)):
        return False
    return bool(tk.execute and not tk.fake_desktop and playwright_available())


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _clean_text(value: Any, limit: int = _MAX_TITLE_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in value)
    return " ".join(cleaned.split())[:limit]


def _diagram_rect(value: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    numbers: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        numbers.append(number)
    return (numbers[0], numbers[1], numbers[2], numbers[3])


def _diagram_geometry_close(
    anchor: tuple[str, tuple[float, float, float, float], tuple[float, float, float, float]],
    current: tuple[str, tuple[float, float, float, float], tuple[float, float, float, float]],
) -> bool:
    if anchor[0] != current[0]:
        return False
    for left, right in ((anchor[1], current[1]), (anchor[2], current[2])):
        for a, b in zip(left, right):
            if abs(a - b) > _DIAGRAM_RECT_TOLERANCE:
                return False
    return True


def sanitize_url(url: Any) -> str:
    """Return an http(s) URL with query, fragment and credentials hidden."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme and parsed.netloc:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:
            port = None
        netloc = host + (f":{port}" if port else "")
        path = parsed.path or "/"
        return urlunsplit((parsed.scheme.lower(), netloc, path, "", ""))
    if parsed.scheme:
        return f"{parsed.scheme.lower()}:{parsed.path}"
    return ""


def _resolve_http_url(href: Any, base: Any) -> str | None:
    if not isinstance(href, str) or not href.strip():
        return None
    base_text = base if isinstance(base, str) else ""
    try:
        resolved = urljoin(base_text, href.strip())
    except ValueError:
        return None
    try:
        _validate_open_url(resolved)
    except ValueError:
        return None
    return resolved


def _normalized_tokens(value: str) -> tuple[str, set[str]]:
    normalized = " ".join(re.sub(r"[^a-z0-9]+", " ", value.lower()).split())
    return normalized, set(normalized.split())


def _is_sensitive_text(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    normalized, tokens = _normalized_tokens(value)
    if tokens & _SENSITIVE_WORDS:
        return True
    if any(phrase in normalized for phrase in _SENSITIVE_PHRASES):
        return True
    lowered = value.lower()
    return any(word in lowered for word in _SENSITIVE_CJK)


def _is_dangerous_button_name(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    normalized, tokens = _normalized_tokens(value)
    if tokens & _DANGEROUS_WORDS:
        return True
    if any(phrase in normalized for phrase in _DANGEROUS_PHRASES):
        return True
    lowered = value.lower()
    return any(word in lowered for word in _DANGEROUS_CJK)


def _validate_name(value: Any, action: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrowserValidationError(f"{action} requires a non-empty name")
    if len(value) > MAX_TARGET_TEXT_LENGTH or _has_control_chars(value):
        raise BrowserValidationError("name is invalid or too long")
    return value


def _validate_frame_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise BrowserValidationError("frame_url must be a non-empty string")
    if len(value) > MAX_URL_LENGTH:
        raise BrowserValidationError("frame_url length is out of range")
    if "?" in value or "#" in value:
        raise BrowserValidationError("frame_url must not include a query or fragment")
    try:
        _validate_open_url(value)
    except ValueError as exc:
        raise BrowserValidationError(str(exc)) from None
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise BrowserValidationError("frame_url is not a valid http/https URL") from None
    if parsed.query or parsed.fragment:
        raise BrowserValidationError("frame_url must not include a query or fragment")
    normalized = sanitize_url(value)
    if not normalized.startswith(("http://", "https://")):
        raise BrowserValidationError("frame_url must be an http or https URL")
    return normalized


def _validate_single_action(
    arguments: Any, *, allow_interaction: bool, in_batch: bool = False
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise BrowserValidationError("arguments must be an object")
    action = arguments.get("action")
    if not isinstance(action, str) or action not in _ACTION_KEYS:
        raise BrowserValidationError(
            "action must be one of: " + ", ".join(sorted(_ACTION_KEYS))
        )
    if action == "batch":
        if in_batch:
            raise BrowserValidationError("batch cannot be nested")
        extra = sorted(str(key)[:40] for key in arguments if key not in _ACTION_KEYS["batch"])
        if extra:
            raise BrowserValidationError("unexpected argument(s): " + ", ".join(extra))
        steps = arguments.get("steps")
        if not isinstance(steps, list):
            raise BrowserValidationError("batch requires a steps list")
        if not 1 <= len(steps) <= _MAX_BATCH_STEPS:
            raise BrowserValidationError(
                f"steps must contain 1 to {_MAX_BATCH_STEPS} actions"
            )
        validated: list[dict[str, Any]] = []
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise BrowserValidationError(
                    f"steps[{index}]: each step must be an object"
                )
            try:
                validated.append(
                    _validate_single_action(
                        step, allow_interaction=allow_interaction, in_batch=True
                    )
                )
            except BrowserValidationError as exc:
                raise BrowserValidationError(f"steps[{index}]: {exc.message}") from None
        return {"action": "batch", "steps": validated}

    allowed = _ACTION_KEYS[action]
    extra = sorted(str(key)[:40] for key in arguments if key not in allowed)
    if extra:
        raise BrowserValidationError("unexpected argument(s): " + ", ".join(extra))
    if action in {"click", "fill", "diagram_add_child"} and not allow_interaction:
        raise BrowserValidationError(
            f"{action} requires browser.allow_interaction=true"
        )
    if action == "diagram_add_child" and in_batch:
        raise BrowserValidationError("diagram_add_child is not allowed in batch")

    if action == "open":
        url = arguments.get("url")
        if not isinstance(url, str):
            raise BrowserValidationError("open requires a string url")
        if not 1 <= len(url) <= MAX_URL_LENGTH:
            raise BrowserValidationError("url length is out of range")
        try:
            _validate_open_url(url)
        except ValueError as exc:
            raise BrowserValidationError(str(exc)) from None
        new_tab = arguments.get("new_tab", False)
        if not isinstance(new_tab, bool):
            raise BrowserValidationError("new_tab must be a boolean")
        return {"action": "open", "url": url, "new_tab": new_tab}

    if action == "switch":
        tab_id = arguments.get("tab_id")
        if not isinstance(tab_id, str) or not _TAB_ID_RE.match(tab_id):
            raise BrowserValidationError("tab_id must be a short identifier")
        return {"action": "switch", "tab_id": tab_id}

    if action == "follow":
        return {"action": "follow", "name": _validate_name(arguments.get("name"), "follow")}

    if action == "click":
        result = {"action": "click", "name": _validate_name(arguments.get("name"), "click")}
        if "frame_url" in arguments:
            result["frame_url"] = _validate_frame_url(arguments.get("frame_url"))
        return result

    if action == "fill":
        name = _validate_name(arguments.get("name"), "fill")
        text = arguments.get("text")
        if not isinstance(text, str) or not text:
            raise BrowserValidationError("fill requires non-empty text")
        if len(text) > MAX_TEXT_LENGTH:
            raise BrowserValidationError("text is too long")
        if any(
            (ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in text
        ):
            raise BrowserValidationError("text contains control characters")
        return {"action": "fill", "name": name, "text": text}

    if action == "scroll":
        dy = arguments.get("dy")
        if isinstance(dy, bool) or not isinstance(dy, int):
            raise BrowserValidationError("scroll requires an integer dy")
        if not -_MAX_SCROLL_DY <= dy <= _MAX_SCROLL_DY:
            raise BrowserValidationError(
                f"dy must be between -{_MAX_SCROLL_DY} and {_MAX_SCROLL_DY}"
            )
        return {"action": "scroll", "dy": dy}

    if action == "wait_text":
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            raise BrowserValidationError("wait_text requires non-empty text")
        if len(text) > MAX_TARGET_TEXT_LENGTH or _has_control_chars(text):
            raise BrowserValidationError("text is invalid or too long")
        timeout_s = arguments.get("timeout_s")
        if timeout_s is not None:
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
                raise BrowserValidationError("timeout_s must be a number")
            timeout_s = float(timeout_s)
            if not math.isfinite(timeout_s) or not 0 < timeout_s <= _MAX_WAIT_TIMEOUT_S:
                raise BrowserValidationError(
                    f"timeout_s must be greater than 0 and at most {_MAX_WAIT_TIMEOUT_S:g}"
                )
        result: dict[str, Any] = {
            "action": "wait_text",
            "text": text,
            "timeout_s": timeout_s,
        }
        if "frame_url" in arguments:
            result["frame_url"] = _validate_frame_url(arguments.get("frame_url"))
        return result

    if action == "inspect":
        result = {"action": "inspect"}
        if "frame_url" in arguments:
            result["frame_url"] = _validate_frame_url(arguments.get("frame_url"))
        return result

    if action == "diagram_add_child":
        frame_url = _validate_frame_url(arguments.get("frame_url"))
        if frame_url != _DIAGRAM_EMBED_FRAME_URL:
            raise BrowserValidationError(
                "diagram_add_child only supports the Xmind embed editor frame"
            )
        return {
            "action": "diagram_add_child",
            "frame_url": frame_url,
            "name": _validate_name(
                arguments.get("name"), "diagram_add_child"
            ),
        }

    return {"action": action}


def validate_browser_arguments(
    arguments: Any, *, allow_interaction: bool = False
) -> dict[str, Any]:
    """Strictly validate one ``tkydive.browser`` argument object.

    Raw arguments are checked before FastMCP coerces or drops anything. Batch
    steps are validated up front without executing anything. Errors never echo
    untrusted values.
    """
    return _validate_single_action(arguments, allow_interaction=allow_interaction)


class BrowserController:
    """Owns one isolated Edge instance for the lifetime of the MCP session."""

    def __init__(self, config: TkydiveBrowserConfig, manager: Any) -> None:
        self.config = config
        self.manager = manager
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}
        self._current_tab: str | None = None
        self._next_tab = 0
        self._lock = asyncio.Lock()
        self._shutdown = False

    @property
    def timeout_ms(self) -> int:
        return max(100, int(float(self.config.timeout_s) * 1000))

    @property
    def started(self) -> bool:
        return self._browser is not None

    async def handle(self, arguments: Any) -> dict:
        try:
            request = validate_browser_arguments(
                arguments,
                allow_interaction=bool(getattr(self.config, "allow_interaction", False)),
            )
        except BrowserValidationError as exc:
            return BrowserOperationError("ValidationError", str(exc)).to_payload()
        async with self._lock:
            if self._shutdown:
                return BrowserOperationError(
                    "ShutdownError", "browser service is shutting down"
                ).to_payload()
            begin = getattr(self.manager, "begin_browser_operation", None)
            if callable(begin):
                blocked = await begin()
                if blocked is not None:
                    return blocked
            try:
                return await self._dispatch(request)
            except BrowserOperationError as exc:
                return exc.to_payload()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never leak raw page data
                logger.error("Browser action failed: %s", type(exc).__name__)
                return BrowserOperationError(
                    "BrowserError", f"browser action failed: {type(exc).__name__}"
                ).to_payload()
            finally:
                end = getattr(self.manager, "end_browser_operation", None)
                if callable(end):
                    try:
                        await end()
                    except Exception:  # noqa: BLE001 - cleanup must not mask result
                        pass

    async def shutdown(self) -> None:
        """Close the dedicated browser and Playwright without touching other Edge."""
        self._shutdown = True
        async with self._lock:
            await self._close_browser()

    # ------------------------------------------------------------------
    # Dispatch / helpers
    # ------------------------------------------------------------------
    async def _dispatch(self, request: dict[str, Any]) -> dict:
        self._check_emergency()
        if request["action"] == "batch":
            return await self._batch(request["steps"])
        return await self._dispatch_single(request)

    async def _dispatch_single(
        self, request: dict[str, Any], *, deadline: float | None = None
    ) -> dict:
        self._check_emergency()
        action = request["action"]
        if action == "open":
            return await self._open(
                request["url"], request["new_tab"], deadline=deadline
            )
        if action == "tabs":
            return await self._tabs()
        if action == "switch":
            return await self._switch(request["tab_id"])
        if action == "inspect":
            return await self._inspect(
                request.get("frame_url"), deadline=deadline
            )
        if action == "follow":
            return await self._follow(request["name"], deadline=deadline)
        if action == "back":
            return await self._back(deadline=deadline)
        if action == "wait_text":
            return await self._wait_text(
                request["text"],
                request.get("timeout_s"),
                frame_url=request.get("frame_url"),
                deadline=deadline,
            )
        if action == "scroll":
            return await self._scroll(request["dy"], deadline=deadline)
        if action == "click":
            return await self._click(
                request["name"],
                frame_url=request.get("frame_url"),
                deadline=deadline,
            )
        if action == "fill":
            return await self._fill(
                request["name"], request["text"], deadline=deadline
            )
        if action == "diagram_add_child":
            return await self._diagram_add_child(
                request["frame_url"], request["name"], deadline=deadline
            )
        raise BrowserOperationError("ValidationError", "unknown browser action")

    def _check_emergency(self) -> None:
        engaged = getattr(self.manager, "emergency_stop_engaged", None)
        if callable(engaged) and engaged():
            raise BrowserOperationError(
                "EmergencyStopEngaged",
                "emergency stop is engaged; browser actions are blocked",
            )

    def _prune_pages(self) -> None:
        closed = [tab_id for tab_id, page in self._pages.items() if page.is_closed()]
        for tab_id in closed:
            self._pages.pop(tab_id, None)
        if self._current_tab not in self._pages:
            self._current_tab = next(reversed(self._pages), None)

    async def _ensure_browser(self) -> None:
        if self._shutdown:
            raise BrowserOperationError("ShutdownError", "browser service is shutting down")
        if self._browser is not None and self._context is not None:
            try:
                if self._browser.is_connected():
                    return
            except Exception:  # noqa: BLE001 - stale connection
                pass
            await self._close_browser()
        try:
            from playwright.async_api import async_playwright  # noqa: PLC0415
        except Exception:  # noqa: BLE001 - optional dependency missing/broken
            raise BrowserOperationError(
                "BrowserUnavailable", "playwright is not installed"
            ) from None
        try:
            playwright = await async_playwright().start()
        except Exception:  # noqa: BLE001 - launch failure diagnostics only
            raise BrowserOperationError(
                "BrowserLaunchError", "failed to start Playwright"
            ) from None
        browser = None
        try:
            # Fresh temporary profile, isolated context, no debug port argument.
            browser = await playwright.chromium.launch(
                channel="msedge", headless=bool(self.config.headless)
            )
            context = await browser.new_context(accept_downloads=False)
        except Exception:  # noqa: BLE001 - never echo launch command/URLs
            if browser is not None:
                try:
                    await browser.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                await playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            raise BrowserOperationError(
                "BrowserLaunchError", "failed to launch dedicated Edge browser"
            ) from None
        self._playwright = playwright
        self._browser = browser
        self._context = context
        self._pages = {}
        self._current_tab = None
        self._next_tab = 0

    async def _close_browser(self) -> None:
        context, self._context = self._context, None
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        self._pages = {}
        self._current_tab = None
        if context is not None:
            try:
                await context.close()
            except Exception:  # noqa: BLE001
                pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:  # noqa: BLE001
                pass

    async def _new_page(self) -> tuple[Any, str]:
        await self._ensure_browser()
        assert self._context is not None
        try:
            page = await self._context.new_page()
        except Exception:  # noqa: BLE001
            raise BrowserOperationError(
                "BrowserError", "failed to create browser tab"
            ) from None
        self._next_tab += 1
        tab_id = f"tab-{self._next_tab}"
        self._pages[tab_id] = page
        self._current_tab = tab_id
        return page, tab_id

    def _current_page(self) -> tuple[Any, str]:
        self._prune_pages()
        if not self._pages:
            raise BrowserOperationError("NoTab", "no browser tab is open; call open first")
        if self._current_tab is None or self._current_tab not in self._pages:
            self._current_tab = next(reversed(self._pages))
        return self._pages[self._current_tab], self._current_tab

    async def _page_title(self, page: Any) -> str:
        try:
            title = await asyncio.wait_for(page.title(), timeout=0.5)
        except Exception:  # noqa: BLE001
            return ""
        return _clean_text(title, _MAX_TITLE_CHARS)

    async def _page_url(self, page: Any) -> str:
        try:
            return sanitize_url(page.url)
        except Exception:  # noqa: BLE001
            return ""

    def _navigation_error(self, exc: Exception) -> tuple[str, str]:
        name = type(exc).__name__
        text = str(exc).lower()
        if "download is starting" in text or "accept_downloads" in text:
            return "DownloadBlocked", "downloads are not allowed"
        if name == "TimeoutError" or "timeout" in name.lower():
            return "TimeoutError", "navigation timed out"
        match = re.search(r"net::(ERR_[A-Z_]+)", str(exc))
        if match:
            return "NavigationError", f"navigation failed: {match.group(1)}"
        return "NavigationError", "navigation failed"

    def _redirect_chain(self, response: Any) -> list[str]:
        urls: list[str] = []
        request = getattr(response, "request", None)
        seen = 0
        while request is not None and seen < 10:
            urls.append(sanitize_url(getattr(request, "url", "") or ""))
            request = getattr(request, "redirected_from", None)
            seen += 1
        urls.reverse()
        final = sanitize_url(getattr(response, "url", "") or "")
        if not urls or urls[-1] != final:
            urls.append(final)
        return [url for url in urls if url]

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int(round((time.monotonic() - started) * 1000)))

    def _deadline_remaining(self, deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BrowserOperationError("TimeoutError", "batch time limit exceeded")
        return remaining

    def _interaction_timeout(self, deadline: float | None) -> float:
        timeout_s = max(0.05, float(self.config.timeout_s))
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            timeout_s = min(timeout_s, max(0.001, remaining))
        return timeout_s

    async def _visible_candidates(self, locator: Any) -> list[Any]:
        try:
            total = await locator.count()
        except Exception:  # noqa: BLE001
            total = 0
        visible: list[Any] = []
        for index in range(min(total, _MAX_SCAN_ITEMS)):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible():
                    visible.append(candidate)
            except Exception:  # noqa: BLE001
                continue
        return visible

    async def _candidate_info(
        self, candidate: Any, script: str, timeout_s: float = _EVALUATE_TIMEOUT_S
    ) -> dict[str, Any] | None:
        try:
            info = await asyncio.wait_for(
                candidate.evaluate(script), timeout=max(0.001, timeout_s)
            )
        except Exception:  # noqa: BLE001
            return None
        return info if isinstance(info, dict) else None

    async def _operation_error(
        self,
        kind: str,
        message: str,
        action: str,
        page: Any,
        tab_id: str,
        **extra: Any,
    ) -> BrowserOperationError:
        return BrowserOperationError(
            kind,
            message,
            action=action,
            tab_id=tab_id,
            title=await self._page_title(page),
            url=await self._page_url(page),
            **extra,
        )

    async def _action_exception(
        self, exc: Exception, action: str, page: Any, tab_id: str
    ) -> BrowserOperationError:
        name = type(exc).__name__
        text = str(exc).lower()
        if "download is starting" in text or "accept_downloads" in text:
            kind, message = "DownloadBlocked", "downloads are not allowed"
        elif name == "TimeoutError" or "timeout" in name.lower() or "timeout" in text:
            kind, message = "TimeoutError", f"{action} timed out"
        else:
            kind, message = "BrowserError", f"{action} failed"
        return await self._operation_error(kind, message, action, page, tab_id)

    async def _target_state(
        self, page: Any, tab_id: str, action: str, started: float, **extra: Any
    ) -> dict:
        payload: dict[str, Any] = {
            "ok": True,
            "action": action,
            "tab_id": tab_id,
            "title": await self._page_title(page),
            "url": await self._page_url(page),
        }
        payload.update(extra)
        payload["elapsed_ms"] = self._elapsed_ms(started)
        return payload

    async def _batch(self, steps: list[dict[str, Any]]) -> dict:
        self._check_emergency()
        if any(step.get("action") == "diagram_add_child" for step in steps):
            raise BrowserOperationError(
                "ValidationError", "diagram_add_child is not allowed in batch"
            )
        started = time.monotonic()
        timeout_s = max(0.01, float(getattr(self.config, "batch_timeout_s", 30.0)))
        deadline = started + timeout_s
        results: list[dict[str, Any]] = []
        failed_step: int | None = None
        error_payload: dict[str, Any] | None = None
        for index, step in enumerate(steps):
            step_started = time.monotonic()
            try:
                self._check_emergency()
                self._deadline_remaining(deadline)
                payload: Any = await self._dispatch_single(step, deadline=deadline)
                ok = isinstance(payload, dict) and payload.get("ok") is True
                if not isinstance(payload, dict):
                    payload = BrowserOperationError(
                        "BrowserError", "browser action returned no payload"
                    ).to_payload()
            except BrowserOperationError as exc:
                payload = exc.to_payload()
                ok = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never leak raw page data
                logger.error("Browser batch step failed: %s", type(exc).__name__)
                payload = BrowserOperationError(
                    "BrowserError", f"browser action failed: {type(exc).__name__}"
                ).to_payload()
                ok = False
            elapsed = self._elapsed_ms(step_started)
            entry = {
                "index": index,
                "action": step["action"],
                "ok": ok,
                "elapsed_ms": elapsed,
                "result": payload,
            }
            results.append(entry)
            if not ok:
                failed_step = index
                error = payload.get("error") if isinstance(payload, dict) else None
                error_payload = (
                    error
                    if isinstance(error, dict)
                    else {"type": "BrowserError", "message": "step failed"}
                )
                break
            if time.monotonic() > deadline:
                failed_step = index
                error_payload = {
                    "type": "TimeoutError",
                    "message": "batch time limit exceeded",
                }
                entry["ok"] = False
                entry["result"] = {**payload, "ok": False, "error": error_payload}
                break
        summary: dict[str, Any] = {
            "ok": failed_step is None,
            "action": "batch",
            "steps": results,
            "completed_steps": sum(1 for item in results if item["ok"]),
            "failed_step": failed_step,
            "total_elapsed_ms": self._elapsed_ms(started),
        }
        if failed_step is not None:
            summary["error"] = error_payload
        return summary

    async def _evaluate(
        self,
        page: Any,
        script: str,
        arg: Any = None,
        timeout_s: float = _EVALUATE_TIMEOUT_S,
    ) -> Any:
        try:
            if arg is None:
                result = await asyncio.wait_for(page.evaluate(script), timeout=timeout_s)
            else:
                result = await asyncio.wait_for(
                    page.evaluate(script, arg), timeout=timeout_s
                )
        except Exception:  # noqa: BLE001 - page may be busy/navigating
            return None
        return result

    async def _dom_snapshot(
        self, page: Any, *, timeout_s: float = 0.5
    ) -> dict[str, Any]:
        data = await self._evaluate(
            page, _DOM_STATE_JS, timeout_s=max(0.001, timeout_s)
        )
        if not isinstance(data, dict):
            return {
                "title": "",
                "hasBody": False,
                "hasText": False,
                "readyState": "",
            }
        title = data.get("title")
        ready_state = data.get("readyState")
        return {
            "title": title if isinstance(title, str) else "",
            "hasBody": bool(data.get("hasBody")),
            "hasText": bool(data.get("hasText")),
            "readyState": ready_state if isinstance(ready_state, str) else "",
        }

    async def _wait_domcontentloaded(
        self,
        page: Any,
        deadline: float,
        *,
        max_wait_ms: int = _INITIAL_DOM_WAIT_MS,
    ) -> bool:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return False
        wait_ms = max(1, min(remaining_ms, max_wait_ms))
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=wait_ms)
            return True
        except Exception:  # noqa: BLE001 - delayed script or timeout
            return False

    def _snapshot_timeout(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0.001
        return max(0.001, min(0.5, remaining))

    async def _readable_snapshot(
        self, page: Any, deadline: float
    ) -> tuple[dict[str, Any], str]:
        snapshot = await self._dom_snapshot(
            page, timeout_s=self._snapshot_timeout(deadline)
        )
        title = _clean_text(snapshot["title"], _MAX_TITLE_CHARS)
        if not title:
            title = await self._page_title(page)
        return snapshot, title

    async def _navigation_payload(
        self,
        action: str,
        page: Any,
        tab_id: str,
        response: Any,
        started: float,
        deadline: float,
        *,
        commit_started: float | None = None,
    ) -> dict:
        status: int | None = None
        chain: list[str] = []
        if response is not None:
            try:
                status = int(response.status)
            except Exception:  # noqa: BLE001
                status = None
            chain = self._redirect_chain(response)
        redirect_count = max(0, len(chain) - 1)
        commit_at = commit_started if commit_started is not None else time.monotonic()
        wait_deadline = min(deadline, commit_at + _NAV_READY_MAX_WAIT_S)
        self._check_emergency()
        domcontentloaded = await self._wait_domcontentloaded(page, wait_deadline)
        self._check_emergency()
        snapshot, title = await self._readable_snapshot(page, wait_deadline)
        readable = (
            bool(snapshot["hasBody"]) and bool(snapshot["hasText"]) and bool(title)
        )
        http_error = status is not None and status >= 400
        if not readable and not http_error:
            # HTTP 200 with an initially empty/not-yet-rendered DOM (for example
            # DataTables/jQuery): poll briefly within the remaining budget,
            # capped at ~4s from commit and never past the original deadline.
            while True:
                self._check_emergency()
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(_NAV_READY_POLL_INTERVAL_S, remaining))
                self._check_emergency()
                snapshot, title = await self._readable_snapshot(page, wait_deadline)
                readable = (
                    bool(snapshot["hasBody"])
                    and bool(snapshot["hasText"])
                    and bool(title)
                )
                if readable:
                    break
        self._check_emergency()
        url = await self._page_url(page)
        ready_state = snapshot["readyState"]
        dom_ready = ready_state == "complete" or (
            ready_state == "interactive" and domcontentloaded
        )
        readiness = (
            "complete"
            if readable and dom_ready
            else ("partial" if readable else "empty")
        )
        payload: dict[str, Any] = {
            "action": action,
            "tab_id": tab_id,
            "title": title,
            "url": url,
            "status": status,
            "redirected": redirect_count > 0,
            "redirect_count": redirect_count,
            "readiness": readiness,
            "elapsed_ms": self._elapsed_ms(started),
        }
        if redirect_count > 0:
            payload["redirect_chain"] = chain
        if http_error:
            payload["ok"] = False
            payload["error"] = {
                "type": "HttpError",
                "message": f"HTTP {status}",
                "status": status,
            }
            return payload
        if not readable:
            raise BrowserOperationError(
                "TimeoutError",
                "navigation committed but no readable DOM before timeout",
                **payload,
            )
        payload["ok"] = True
        payload["inspect_available"] = True
        payload["wait_text_available"] = True
        return payload

    async def _goto(
        self,
        action: str,
        page: Any,
        tab_id: str,
        url: str,
        *,
        deadline: float | None = None,
    ) -> dict:
        self._check_emergency()
        started = time.monotonic()
        timeout_s = self.timeout_ms / 1000.0
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            timeout_s = min(timeout_s, max(0.001, remaining))
        timeout_ms = max(1, int(timeout_s * 1000))
        nav_deadline = started + timeout_ms / 1000.0
        try:
            response = await page.goto(
                url, wait_until="commit", timeout=timeout_ms
            )
        except Exception as exc:  # noqa: BLE001 - classify safely
            kind, message = self._navigation_error(exc)
            raise BrowserOperationError(
                kind,
                message,
                action=action,
                tab_id=tab_id,
                title=await self._page_title(page),
                url=sanitize_url(url),
                status=None,
                redirected=False,
                redirect_count=0,
                elapsed_ms=self._elapsed_ms(started),
            ) from None
        commit_started = time.monotonic()
        if response is None:
            raise BrowserOperationError(
                "TimeoutError",
                "navigation returned no HTTP response",
                action=action,
                tab_id=tab_id,
                title=await self._page_title(page),
                url=sanitize_url(url),
                status=None,
                redirected=False,
                redirect_count=0,
                elapsed_ms=self._elapsed_ms(started),
            )
        self._check_emergency()
        return await self._navigation_payload(
            action,
            page,
            tab_id,
            response,
            started,
            nav_deadline,
            commit_started=commit_started,
        )

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    async def _open(
        self, url: str, new_tab: bool, *, deadline: float | None = None
    ) -> dict:
        self._check_emergency()
        if new_tab:
            page, tab_id = await self._new_page()
        else:
            self._prune_pages()
            if self._current_tab in self._pages:
                tab_id = self._current_tab or ""
                page = self._pages[tab_id]
            else:
                page, tab_id = await self._new_page()
        return await self._goto("open", page, tab_id, url, deadline=deadline)

    async def _tabs(self) -> dict:
        self._prune_pages()
        tabs: list[dict] = []
        for tab_id, page in self._pages.items():
            tabs.append(
                {
                    "tab_id": tab_id,
                    "title": await self._page_title(page),
                    "url": await self._page_url(page),
                    "active": tab_id == self._current_tab,
                }
            )
        return {
            "ok": True,
            "action": "tabs",
            "tabs": tabs,
            "current_tab_id": self._current_tab,
        }

    async def _switch(self, tab_id: str) -> dict:
        self._prune_pages()
        if tab_id not in self._pages:
            raise BrowserOperationError(
                "TabNotFound", "unknown or closed tab_id", action="switch", tab_id=tab_id
            )
        self._current_tab = tab_id
        page = self._pages[tab_id]
        return {
            "ok": True,
            "action": "switch",
            "tab_id": tab_id,
            "title": await self._page_title(page),
            "url": await self._page_url(page),
        }

    def _direct_child_frames(self, page: Any) -> list[Any]:
        try:
            main = page.main_frame
            child_frames = getattr(main, "child_frames", None)
            if callable(child_frames):
                child_frames = child_frames()
            if child_frames is None:
                return []
            return list(child_frames)
        except Exception:  # noqa: BLE001 - frame tree may be unavailable
            return []

    def _frame_detached(self, frame: Any) -> bool:
        try:
            check = getattr(frame, "is_detached", None)
            if callable(check):
                return bool(check())
        except Exception:  # noqa: BLE001
            return True
        return False

    def _child_frame_urls(self, page: Any) -> tuple[list[str], bool]:
        urls: list[str] = []
        truncated = False
        for frame in self._direct_child_frames(page):
            if self._frame_detached(frame):
                continue
            frame_url = sanitize_url(getattr(frame, "url", "") or "")
            if not frame_url.startswith(("http://", "https://")):
                continue
            if len(urls) >= _MAX_FRAME_URLS:
                truncated = True
                break
            urls.append(frame_url)
        return urls, truncated

    async def _resolve_child_frame(
        self, page: Any, tab_id: str, action: str, frame_url: str
    ) -> Any:
        matches: list[Any] = []
        for frame in self._direct_child_frames(page):
            if self._frame_detached(frame):
                continue
            url = sanitize_url(getattr(frame, "url", "") or "")
            if url == frame_url:
                matches.append(frame)
        if not matches:
            raise await self._operation_error(
                "FrameNotFound",
                "no direct child frame matches frame_url",
                action,
                page,
                tab_id,
                frame_url=frame_url,
            )
        if len(matches) > 1:
            raise await self._operation_error(
                "AmbiguousFrame",
                "multiple direct child frames match frame_url",
                action,
                page,
                tab_id,
                frame_url=frame_url,
            )
        return matches[0]

    def _parse_inspect_data(
        self, data: Any, base_url: str
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        links: list[dict[str, Any]] = []
        buttons: list[str] = []
        svg_texts: list[str] = []
        if not isinstance(data, dict):
            return links, buttons, svg_texts
        raw_links = data.get("links")
        if isinstance(raw_links, list):
            for item in raw_links[:_MAX_SCAN_ITEMS]:
                if len(links) >= _DEFAULT_INSPECT_LIMIT:
                    break
                if not isinstance(item, dict):
                    continue
                name = _clean_text(item.get("name"), _MAX_NAME_CHARS)
                href = item.get("href")
                resolved = (
                    _resolve_http_url(href, base_url)
                    if isinstance(href, str)
                    else None
                )
                safe = sanitize_url(resolved) if resolved else None
                if not name and not safe:
                    continue
                links.append({"name": name or (safe or ""), "url": safe})
        raw_buttons = data.get("buttons")
        if isinstance(raw_buttons, list):
            for item in raw_buttons[:_MAX_SCAN_ITEMS]:
                if len(buttons) >= _DEFAULT_INSPECT_LIMIT:
                    break
                if not isinstance(item, dict):
                    continue
                name = _clean_text(item.get("name"), _MAX_NAME_CHARS)
                if name:
                    buttons.append(name)
        raw_svg_texts = data.get("svgTexts")
        if isinstance(raw_svg_texts, list):
            for item in raw_svg_texts[:_MAX_SCAN_ITEMS]:
                if len(svg_texts) >= _MAX_FRAME_SVG_TEXTS:
                    break
                text = _clean_text(item, _MAX_SVG_TEXT_CHARS)
                if text:
                    svg_texts.append(text)
        return links, buttons, svg_texts

    async def _inspect(
        self, frame_url: str | None = None, *, deadline: float | None = None
    ) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        title = await self._page_title(page)
        url = await self._page_url(page)
        frame: Any = None
        if frame_url is not None:
            frame = await self._resolve_child_frame(
                page, tab_id, "inspect", frame_url
            )
        evaluate_timeout = _EVALUATE_TIMEOUT_S
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            evaluate_timeout = min(evaluate_timeout, max(0.001, remaining))
        if frame is None:
            data = await self._evaluate(
                page,
                _INSPECT_JS,
                {"limit": _DEFAULT_INSPECT_LIMIT, "scan": _MAX_SCAN_ITEMS},
                timeout_s=evaluate_timeout,
            )
            links, buttons, _ = self._parse_inspect_data(data, page.url)
            frames, frames_truncated = self._child_frame_urls(page)
            return {
                "ok": True,
                "action": "inspect",
                "tab_id": tab_id,
                "title": title,
                "url": url,
                "links": links,
                "buttons": buttons,
                "frames": frames,
                "truncated": len(links) >= _DEFAULT_INSPECT_LIMIT
                or len(buttons) >= _DEFAULT_INSPECT_LIMIT
                or frames_truncated,
            }
        data = await self._evaluate(
            frame,
            _INSPECT_JS,
            {
                "limit": _DEFAULT_INSPECT_LIMIT,
                "scan": _MAX_SCAN_ITEMS,
                "svgLimit": _MAX_FRAME_SVG_TEXTS,
            },
            timeout_s=evaluate_timeout,
        )
        base_url = getattr(frame, "url", "") or page.url
        links, buttons, svg_texts = self._parse_inspect_data(data, base_url)
        return {
            "ok": True,
            "action": "inspect",
            "tab_id": tab_id,
            "title": title,
            "url": url,
            "frame_url": frame_url,
            "links": links,
            "buttons": buttons,
            "svg_texts": svg_texts,
            "truncated": len(links) >= _DEFAULT_INSPECT_LIMIT
            or len(buttons) >= _DEFAULT_INSPECT_LIMIT
            or len(svg_texts) >= _MAX_FRAME_SVG_TEXTS,
        }

    async def _follow(self, name: str, *, deadline: float | None = None) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        locator = page.get_by_role("link", name=name, exact=True)
        visible = await self._visible_candidates(locator)
        if not visible:
            raise await self._operation_error(
                "LinkNotFound",
                "no visible link with that exact accessible name",
                "follow",
                page,
                tab_id,
            )
        if len(visible) > 1:
            raise await self._operation_error(
                "AmbiguousLink",
                "multiple visible links have that exact accessible name",
                "follow",
                page,
                tab_id,
            )
        link = visible[0]
        try:
            href = await link.get_attribute("href")
        except Exception:  # noqa: BLE001
            href = None
        if not isinstance(href, str) or not href.strip():
            raise await self._operation_error(
                "InvalidLink", "link has no navigable URL", "follow", page, tab_id
            )
        try:
            has_download = await link.get_attribute("download") is not None
        except Exception:  # noqa: BLE001
            has_download = True
        if has_download:
            raise await self._operation_error(
                "DownloadBlocked",
                "download links are not allowed",
                "follow",
                page,
                tab_id,
            )
        resolved = urljoin(page.url, href.strip())
        try:
            _validate_open_url(resolved)
        except ValueError:
            raise await self._operation_error(
                "InvalidLink",
                "link target is not an allowed http/https URL",
                "follow",
                page,
                tab_id,
            ) from None
        return await self._goto("follow", page, tab_id, resolved, deadline=deadline)

    async def _back(self, *, deadline: float | None = None) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        started = time.monotonic()
        timeout_s = self.timeout_ms / 1000.0
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            timeout_s = min(timeout_s, max(0.001, remaining))
        timeout_ms = max(1, int(timeout_s * 1000))
        nav_deadline = started + timeout_ms / 1000.0
        try:
            response = await page.go_back(
                wait_until="commit", timeout=timeout_ms
            )
        except Exception as exc:  # noqa: BLE001
            kind, message = self._navigation_error(exc)
            raise BrowserOperationError(
                kind,
                message,
                action="back",
                tab_id=tab_id,
                title=await self._page_title(page),
                url=await self._page_url(page),
                status=None,
                redirected=False,
                redirect_count=0,
                elapsed_ms=self._elapsed_ms(started),
            ) from None
        commit_started = time.monotonic()
        self._check_emergency()
        if response is None:
            raise BrowserOperationError(
                "NoHistory",
                "no previous page in tab history",
                action="back",
                tab_id=tab_id,
                title=await self._page_title(page),
                url=await self._page_url(page),
                elapsed_ms=self._elapsed_ms(started),
            )
        return await self._navigation_payload(
            "back",
            page,
            tab_id,
            response,
            started,
            nav_deadline,
            commit_started=commit_started,
        )

    async def _wait_text(
        self,
        text: str,
        timeout_s: float | None,
        *,
        frame_url: str | None = None,
        deadline: float | None = None,
    ) -> dict:
        page, tab_id = self._current_page()
        timeout = float(timeout_s) if timeout_s is not None else float(self.config.timeout_s)
        timeout = max(0.05, min(timeout, _MAX_WAIT_TIMEOUT_S))
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            timeout = min(timeout, max(0.001, remaining))
        deadline = time.monotonic() + timeout
        target: Any = page
        if frame_url is not None:
            while True:
                self._check_emergency()
                try:
                    target = await self._resolve_child_frame(
                        page, tab_id, "wait_text", frame_url
                    )
                    break
                except BrowserOperationError as exc:
                    if exc.kind != "FrameNotFound":
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    await asyncio.sleep(min(0.1, remaining))
        locator = target.get_by_text(text, exact=False)
        found = False
        while True:
            self._check_emergency()
            try:
                if await locator.first.is_visible():
                    found = True
                    break
            except Exception:  # noqa: BLE001 - page may be navigating
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))
        title = await self._page_title(page)
        url = await self._page_url(page)
        if not found:
            extra = {"frame_url": frame_url} if frame_url is not None else {}
            raise BrowserOperationError(
                "TimeoutError",
                "text did not become visible before timeout",
                action="wait_text",
                tab_id=tab_id,
                title=title,
                url=url,
                timeout_s=timeout,
                **extra,
            )
        payload: dict[str, Any] = {
            "ok": True,
            "action": "wait_text",
            "tab_id": tab_id,
            "title": title,
            "url": url,
            "found": True,
            "timeout_s": timeout,
        }
        if frame_url is not None:
            payload["frame_url"] = frame_url
        return payload

    async def _scroll(self, dy: int, *, deadline: float | None = None) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        started = time.monotonic()
        timeout_s = self._interaction_timeout(deadline)
        try:
            data = await asyncio.wait_for(
                page.evaluate(_SCROLL_JS, dy), timeout=timeout_s
            )
        except TimeoutError:
            raise await self._operation_error(
                "TimeoutError", "scroll timed out", "scroll", page, tab_id
            ) from None
        except Exception as exc:  # noqa: BLE001 - classify safely
            raise await self._action_exception(exc, "scroll", page, tab_id) from None
        self._check_emergency()
        scroll_y = 0
        if isinstance(data, dict):
            try:
                scroll_y = int(data.get("after") or 0)
            except (TypeError, ValueError):
                scroll_y = 0
        return await self._target_state(
            page, tab_id, "scroll", started, scrolled=True, dy=dy, scroll_y=scroll_y
        )

    async def _click_candidates(self, target: Any, name: str) -> list[Any]:
        locators: list[Any] = []
        try:
            locators.append(target.get_by_role("button", name=name, exact=True))
        except Exception:  # noqa: BLE001 - frame may be busy/navigating
            pass
        for role, selector in _CLICK_ROLE_SELECTORS:
            try:
                role_locator = target.get_by_role(role, name=name, exact=True)
                scoped_locator = target.locator(selector)
                locators.append(role_locator.and_(scoped_locator))
            except Exception:  # noqa: BLE001 - frame may be busy/navigating
                continue
        try:
            anchor_locator = target.locator(_CLICK_TEXT_ANCHOR_SELECTOR)
            text_locator = target.get_by_text(name, exact=True)
            locators.append(anchor_locator.and_(text_locator))
        except Exception:  # noqa: BLE001 - frame may be busy/navigating
            pass
        visible: list[Any] = []
        for locator in locators:
            try:
                total = await locator.count()
            except Exception:  # noqa: BLE001 - frame may be busy/navigating
                continue
            if isinstance(total, bool) or not isinstance(total, int):
                continue
            for index in range(total):
                self._check_emergency()
                candidate = locator.nth(index)
                try:
                    if not await candidate.is_visible():
                        continue
                except Exception:  # noqa: BLE001
                    continue
                visible.append(candidate)
                if len(visible) > 1:
                    return visible
        return visible

    async def _click(
        self,
        name: str,
        *,
        frame_url: str | None = None,
        deadline: float | None = None,
    ) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        started = time.monotonic()
        self._interaction_timeout(deadline)
        extra = {"frame_url": frame_url} if frame_url is not None else {}
        if _is_dangerous_button_name(name):
            raise await self._operation_error(
                "UnsafeButton",
                "dangerous actions are not allowed",
                "click",
                page,
                tab_id,
                **extra,
            )
        target: Any = page
        if frame_url is not None:
            target = await self._resolve_child_frame(
                page, tab_id, "click", frame_url
            )
            self._check_emergency()
        candidates = await self._click_candidates(target, name)
        if not candidates:
            raise await self._operation_error(
                "ButtonNotFound",
                "no visible button with that exact accessible name",
                "click",
                page,
                tab_id,
                **extra,
            )
        if len(candidates) > 1:
            raise await self._operation_error(
                "AmbiguousButton",
                "multiple visible buttons have that exact accessible name",
                "click",
                page,
                tab_id,
                **extra,
            )
        candidate = candidates[0]
        info = await self._candidate_info(candidate, _BUTTON_CHECK_JS)
        reason = _button_rejection(info, name)
        if reason:
            raise await self._operation_error(
                "UnsafeButton", reason, "click", page, tab_id, **extra
            )
        timeout_s = self._interaction_timeout(deadline)
        self._check_emergency()
        try:
            await candidate.click(timeout=max(1, int(timeout_s * 1000)))
        except Exception as exc:  # noqa: BLE001 - classify safely
            raise await self._action_exception(exc, "click", page, tab_id) from None
        self._check_emergency()
        return await self._target_state(
            page, tab_id, "click", started, clicked=True, **extra
        )

    async def _fill(
        self, name: str, text: str, *, deadline: float | None = None
    ) -> dict:
        page, tab_id = self._current_page()
        self._check_emergency()
        started = time.monotonic()
        timeout_s = self._interaction_timeout(deadline)
        if _is_sensitive_text(name):
            raise await self._operation_error(
                "UnsafeField",
                "sensitive fields are not allowed",
                "fill",
                page,
                tab_id,
            )
        locator = page.get_by_role("textbox", name=name, exact=True)
        visible = await self._visible_candidates(locator)
        if not visible:
            raise await self._operation_error(
                "FieldNotFound",
                "no visible text field with that exact accessible name",
                "fill",
                page,
                tab_id,
            )
        if len(visible) > 1:
            raise await self._operation_error(
                "AmbiguousField",
                "multiple visible text fields have that exact accessible name",
                "fill",
                page,
                tab_id,
            )
        info = await self._candidate_info(visible[0], _FIELD_CHECK_JS)
        reason = _field_rejection(info, name)
        if reason:
            raise await self._operation_error(
                "UnsafeField", reason, "fill", page, tab_id
            )
        try:
            await visible[0].fill(text, timeout=max(1, int(timeout_s * 1000)))
        except Exception as exc:  # noqa: BLE001 - classify safely
            raise await self._action_exception(exc, "fill", page, tab_id) from None
        self._check_emergency()
        return await self._target_state(
            page, tab_id, "fill", started, filled=True, chars=len(text)
        )

    async def _diagram_node_count(self, frame: Any, timeout_s: float) -> int | None:
        data = await self._evaluate(
            frame,
            _DIAGRAM_COUNT_JS,
            timeout_s=min(_EVALUATE_TIMEOUT_S, max(0.001, timeout_s)),
        )
        if not isinstance(data, dict):
            return None
        count = data.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        return count

    async def _diagram_topic_matches(
        self, frame: Any, name: str, *, deadline: float | None
    ) -> list[Any] | None:
        try:
            locator = frame.locator(_DIAGRAM_TOPIC_SELECTOR)
            total = await locator.count()
        except Exception:  # noqa: BLE001
            return None
        if isinstance(total, bool) or not isinstance(total, int):
            return None
        target = _clean_text(name, _MAX_NAME_CHARS)
        matches: list[Any] = []
        for index in range(min(total, _MAX_SCAN_ITEMS)):
            self._check_emergency()
            remaining = self._deadline_remaining(deadline)
            eval_timeout = _EVALUATE_TIMEOUT_S
            if remaining is not None:
                eval_timeout = min(eval_timeout, max(0.001, remaining))
            candidate = locator.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
            except Exception:  # noqa: BLE001
                continue
            info = await self._candidate_info(
                candidate, _DIAGRAM_TOPIC_CHECK_JS, timeout_s=eval_timeout
            )
            if not isinstance(info, dict):
                continue
            if info.get("visible") is not True or info.get("blocked") is True:
                continue
            text = _clean_text(info.get("text"), _MAX_SVG_TEXT_CHARS)
            if text != target:
                continue
            matches.append(candidate)
            if len(matches) > 1:
                break
        return matches

    async def _diagram_wait_ready_for_tab(
        self,
        page: Any,
        frame: Any,
        *,
        target: str,
        page_url_before: str,
        frame_url_before: str,
        deadline: float | None,
        timeout_s: float,
    ) -> tuple[bool, str, str]:
        start = time.monotonic()
        end = start + min(max(0.05, timeout_s), _DIAGRAM_READY_MAX_WAIT_S)
        if deadline is not None:
            end = min(end, deadline)
        budget = max(0.0, end - start)
        stable_window = min(
            _DIAGRAM_STABLE_WINDOW_S,
            max(0.0, budget * 0.5),
        )
        anchor: tuple[
            str,
            tuple[float, float, float, float],
            tuple[float, float, float, float],
        ] | None = None
        stable_since: float | None = None
        last_focus_ready = False
        last_toolbar_reason = ""
        last_toolbar_label = ""

        def _toolbar_timeout_message() -> str | None:
            if last_focus_ready and last_toolbar_reason not in {"", "ready"}:
                reason_text = _DIAGRAM_TOOLBAR_REASONS.get(
                    last_toolbar_reason,
                    _DIAGRAM_TOOLBAR_REASONS["not_ready"],
                )
                label_text = last_toolbar_label or "Subtopic/子主题"
                return (
                    f"Xmind toolbar {label_text} is not ready ({reason_text}); "
                    "Tab was not pressed"
                )
            return None

        while True:
            self._check_emergency()
            if deadline is not None:
                remaining_deadline = deadline - time.monotonic()
                if remaining_deadline <= 0:
                    message = _toolbar_timeout_message()
                    if message is None:
                        message = "batch time limit exceeded before Tab; Tab was not pressed"
                    return (False, "TimeoutError", message)
                end = min(end, time.monotonic() + remaining_deadline)
            page_url_now = await self._page_url(page)
            frame_url_now = sanitize_url(getattr(frame, "url", "") or "")
            if page_url_now != page_url_before or frame_url_now != frame_url_before:
                return (
                    False,
                    "UrlChanged",
                    "page URL changed after selecting the topic; Tab was not pressed",
                )
            now = time.monotonic()
            if now >= end:
                message = _toolbar_timeout_message()
                if message is None:
                    message = "frame focus could not be confirmed; Tab was not pressed"
                return (False, "UnsafeFocus", message)
            data = await self._evaluate(
                frame,
                _DIAGRAM_FOCUS_JS,
                arg=target,
                timeout_s=min(_EVALUATE_TIMEOUT_S, max(0.001, end - now)),
            )
            sample_now = time.monotonic()
            if isinstance(data, dict):
                if data.get("editing") is True:
                    return (
                        False,
                        "UnsafeFocus",
                        "an input or editable element is active; Tab was not pressed",
                    )
                focus_ready = (
                    data.get("hasFocus") is True
                    and data.get("sheetActive") is True
                    and data.get("activeInSheet") is True
                    and data.get("targetFound") is True
                    and data.get("readyState") == "complete"
                    and data.get("fontsStatus") != "loading"
                )
                toolbar_ready = data.get("toolbarReady") is True
                toolbar_label_raw = data.get("toolbarLabel")
                toolbar_label = (
                    toolbar_label_raw
                    if toolbar_label_raw in _DIAGRAM_TOOLBAR_LABELS
                    else ""
                )
                if toolbar_ready:
                    toolbar_reason = "ready"
                else:
                    toolbar_reason_raw = data.get("toolbarReason")
                    toolbar_reason = (
                        toolbar_reason_raw
                        if toolbar_reason_raw in _DIAGRAM_TOOLBAR_REASONS
                        else "not_ready"
                    )
                last_focus_ready = focus_ready
                last_toolbar_reason = toolbar_reason
                last_toolbar_label = toolbar_label
                if focus_ready and toolbar_ready:
                    active_rect = _diagram_rect(data.get("activeRect"))
                    target_rect = _diagram_rect(data.get("targetRect"))
                    active_tag = data.get("activeTag")
                    if (
                        isinstance(active_tag, str)
                        and active_rect is not None
                        and target_rect is not None
                        and active_rect[2] > 0
                        and active_rect[3] > 0
                        and target_rect[2] > 0
                        and target_rect[3] > 0
                    ):
                        current = (active_tag, active_rect, target_rect)
                        if (
                            anchor is not None
                            and _diagram_geometry_close(anchor, current)
                        ):
                            if (
                                stable_since is not None
                                and sample_now < end
                                and sample_now - stable_since >= stable_window
                            ):
                                return True, "", ""
                        else:
                            anchor = current
                            stable_since = sample_now
                        await asyncio.sleep(
                            min(
                                _DIAGRAM_STABLE_POLL_S,
                                max(0.001, end - time.monotonic()),
                            )
                        )
                        continue
            anchor = None
            stable_since = None
            await asyncio.sleep(
                min(_DIAGRAM_STABLE_POLL_S, max(0.001, end - time.monotonic()))
            )

    async def _diagram_wait_for_added(
        self,
        frame: Any,
        before: int,
        *,
        deadline: float | None,
        timeout_s: float,
    ) -> int | None:
        end = time.monotonic() + max(0.05, min(timeout_s, 3.0))
        last_count: int | None = None
        while True:
            self._check_emergency()
            if deadline is not None:
                remaining_deadline = deadline - time.monotonic()
                if remaining_deadline <= 0:
                    break
                end = min(end, time.monotonic() + remaining_deadline)
            now = time.monotonic()
            if now >= end:
                break
            count = await self._diagram_node_count(
                frame, min(_EVALUATE_TIMEOUT_S, max(0.001, end - now))
            )
            if count is not None:
                last_count = count
                if count > before:
                    return count
            await asyncio.sleep(min(0.05, max(0.001, end - time.monotonic())))
        if last_count is None and (deadline is None or deadline - time.monotonic() > 0):
            last_count = await self._diagram_node_count(frame, 0.1)
        return last_count

    async def _diagram_add_child(
        self, frame_url: str, name: str, *, deadline: float | None = None
    ) -> dict:
        self._check_emergency()
        if not bool(getattr(self.config, "allow_interaction", False)):
            raise BrowserOperationError(
                "ValidationError",
                "diagram_add_child requires browser.allow_interaction=true",
            )
        if frame_url != _DIAGRAM_EMBED_FRAME_URL:
            raise BrowserOperationError(
                "ValidationError",
                "diagram_add_child only supports the Xmind embed editor frame",
            )
        page, tab_id = self._current_page()
        started = time.monotonic()
        timeout_s = self._interaction_timeout(deadline)
        page_url_before = await self._page_url(page)
        if page_url_before != _DIAGRAM_PARENT_PAGE_URL:
            raise await self._operation_error(
                "UnsupportedPage",
                "diagram_add_child is only allowed on the Xmind mind-map-maker page",
                "diagram_add_child",
                page,
                tab_id,
                frame_url=frame_url,
            )
        frame = await self._resolve_child_frame(
            page, tab_id, "diagram_add_child", frame_url
        )
        frame_url_before = sanitize_url(getattr(frame, "url", "") or "")
        before = await self._diagram_node_count(
            frame, min(_EVALUATE_TIMEOUT_S, max(0.05, timeout_s))
        )
        if before is None:
            raise await self._operation_error(
                "DiagramError",
                "could not count diagram nodes before write",
                "diagram_add_child",
                page,
                tab_id,
                frame_url=frame_url,
            )
        matches = await self._diagram_topic_matches(frame, name, deadline=deadline)
        if matches is None:
            raise await self._operation_error(
                "DiagramError",
                "could not scan diagram topics",
                "diagram_add_child",
                page,
                tab_id,
                frame_url=frame_url,
            )
        if not matches:
            raise await self._operation_error(
                "TopicNotFound",
                "no visible topic with that exact text",
                "diagram_add_child",
                page,
                tab_id,
                frame_url=frame_url,
                nodes_before=before,
            )
        if len(matches) > 1:
            raise await self._operation_error(
                "AmbiguousTopic",
                "multiple visible topics have that exact text",
                "diagram_add_child",
                page,
                tab_id,
                frame_url=frame_url,
                nodes_before=before,
            )
        self._check_emergency()
        locator = matches[0]
        timeout_s = self._interaction_timeout(deadline)
        try:
            click_end = time.monotonic() + 3.0
            if deadline is not None:
                click_end = min(click_end, deadline)

            def _click_remaining_ms() -> int:
                return max(1, int((click_end - time.monotonic()) * 1000))

            await locator.scroll_into_view_if_needed(timeout=_click_remaining_ms())
            frame_element = await asyncio.wait_for(
                frame.frame_element(),
                timeout=max(0.001, click_end - time.monotonic()),
            )
            main_hit_js = r"""(el, pt) => {
  const doc = el && el.ownerDocument;
  if (!doc || typeof doc.elementFromPoint !== 'function') return false;
  return doc.elementFromPoint(pt.x, pt.y) === el;
}"""
            child_hit_js = r"""(el) => {
  const interactiveTags = {
    A: true, AREA: true, BUTTON: true, INPUT: true, TEXTAREA: true,
    SELECT: true, OPTION: true, LABEL: true, FORM: true
  };
  const interactiveRoles = {
    button: true, link: true, textbox: true, checkbox: true, radio: true,
    menuitem: true, option: true, tab: true, switch: true, searchbox: true,
    combobox: true, slider: true
  };
  const isEditable = (node) => {
    try {
      if (!node) return false;
      if (node.isContentEditable) return true;
      const attr = node.getAttribute && node.getAttribute('contenteditable');
      if (attr !== null && attr !== undefined &&
          String(attr).trim().toLowerCase() !== 'false') {
        return true;
      }
    } catch (e) {
      return true;
    }
    return false;
  };
  const isInteractive = (node) => {
    let cur = node;
    while (cur && cur.nodeType === 1) {
      const tag = String(cur.tagName || '').toUpperCase();
      if (interactiveTags[tag]) return true;
      if (isEditable(cur)) return true;
      try {
        const role = String(
          (cur.getAttribute && cur.getAttribute('role')) || ''
        ).trim().toLowerCase();
        if (role && interactiveRoles[role]) return true;
      } catch (e) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  };
  try {
    if (!el || typeof el.getBoundingClientRect !== 'function') {
      return { ok: false, reason: 'element' };
    }
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) {
      return { ok: false, reason: 'nobox' };
    }
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const doc = el.ownerDocument;
    if (!doc || typeof doc.elementFromPoint !== 'function') {
      return { ok: false, reason: 'document' };
    }
    const hit = doc.elementFromPoint(x, y);
    if (!hit) return { ok: false, reason: 'nohit' };
    if (hit.ownerDocument && hit.ownerDocument !== doc) {
      return { ok: false, reason: 'document' };
    }
    if (isInteractive(hit)) return { ok: false, reason: 'interactive' };
    const inOwnText = hit === el || !!(el.contains && el.contains(hit));
    let inSvg = false;
    let inForeignObject = false;
    if (!inOwnText) {
      for (let cur = hit; cur && cur.nodeType === 1; cur = cur.parentElement) {
        const tag = String(cur.tagName || '').toUpperCase();
        if (tag === 'SVG') inSvg = true;
        if (tag === 'FOREIGNOBJECT') inForeignObject = true;
      }
    }
    if (
      !inOwnText &&
      !(inSvg && !inForeignObject) &&
      hit !== (el.closest && el.closest('div.sheet-viewer.active'))
    ) {
      return { ok: false, reason: 'outside' };
    }
    return { ok: true, inOwnText: inOwnText };
  } catch (e) {
    return { ok: false, reason: 'error' };
  }
}"""
            clicked = False
            last_center: tuple[float, float] | None = None
            while True:
                remaining = click_end - time.monotonic()
                if remaining <= 0:
                    break
                box = await locator.bounding_box(
                    timeout=max(1, int(remaining * 1000))
                )
                if (
                    not isinstance(box, dict)
                    or float(box.get("width", 0)) <= 0
                    or float(box.get("height", 0)) <= 0
                ):
                    last_center = None
                    await asyncio.sleep(min(0.05, max(0.001, click_end - time.monotonic())))
                    continue
                cx = float(box["x"]) + float(box["width"]) / 2.0
                cy = float(box["y"]) + float(box["height"]) / 2.0
                if (
                    last_center is None
                    or abs(cx - last_center[0]) > 1.0
                    or abs(cy - last_center[1]) > 1.0
                ):
                    last_center = (cx, cy)
                    await asyncio.sleep(min(0.05, max(0.001, click_end - time.monotonic())))
                    continue
                remaining = click_end - time.monotonic()
                if remaining <= 0:
                    break
                main_ok = await asyncio.wait_for(
                    frame_element.evaluate(main_hit_js, {"x": cx, "y": cy}),
                    timeout=max(0.001, remaining),
                )
                remaining = click_end - time.monotonic()
                if remaining <= 0:
                    break
                child_hit = await asyncio.wait_for(
                    locator.evaluate(child_hit_js),
                    timeout=max(0.001, remaining),
                )
                if (
                    main_ok is True
                    and isinstance(child_hit, dict)
                    and child_hit.get("ok") is True
                ):
                    await page.mouse.click(cx, cy)
                    clicked = True
                    break
                if (
                    isinstance(child_hit, dict)
                    and child_hit.get("reason") == "interactive"
                ):
                    raise RuntimeError("diagram click target is interactive")
                last_center = None
                await asyncio.sleep(min(0.05, max(0.0, click_end - time.monotonic())))
            if not clicked:
                raise TimeoutError(
                    "diagram click target did not stabilize before timeout"
                )
        except Exception as exc:  # noqa: BLE001 - classify safely
            base = await self._action_exception(
                exc, "diagram_add_child", page, tab_id
            )
            raise BrowserOperationError(
                base.kind,
                f"{base.message}; write may have been sent — do not repeat; inspect the diagram before retrying",
                **{
                    **base.extra,
                    "frame_url": frame_url,
                    "write_attempted": True,
                    "verified": False,
                    "do_not_repeat": True,
                    "nodes_before": before,
                },
            ) from None
        self._check_emergency()
        ready, kind, message = await self._diagram_wait_ready_for_tab(
            page,
            frame,
            target=_clean_text(name, _MAX_NAME_CHARS),
            page_url_before=page_url_before,
            frame_url_before=frame_url_before,
            deadline=deadline,
            timeout_s=timeout_s,
        )
        if not ready:
            extra: dict[str, Any] = {
                "frame_url": frame_url,
                "write_attempted": True,
                "verified": False,
                "do_not_repeat": True,
                "nodes_before": before,
                "tab_pressed": False,
            }
            if kind == "TimeoutError":
                extra["elapsed_ms"] = self._elapsed_ms(started)
            raise BrowserOperationError(
                kind,
                f"{message}; do not repeat; inspect the diagram before any further attempt",
                action="diagram_add_child",
                tab_id=tab_id,
                title=await self._page_title(page),
                url=await self._page_url(page),
                **extra,
            )
        self._check_emergency()
        try:
            await page.keyboard.press("Tab")
        except Exception as exc:  # noqa: BLE001 - classify safely
            base = await self._action_exception(
                exc, "diagram_add_child", page, tab_id
            )
            raise BrowserOperationError(
                base.kind,
                f"{base.message}; Tab may have been sent — do not repeat; inspect the diagram before retrying",
                **{
                    **base.extra,
                    "frame_url": frame_url,
                    "write_attempted": True,
                    "verified": False,
                    "do_not_repeat": True,
                    "nodes_before": before,
                    "tab_pressed": True,
                },
            ) from None
        after = await self._diagram_wait_for_added(
            frame, before, deadline=deadline, timeout_s=timeout_s
        )
        url_unchanged = (
            await self._page_url(page) == page_url_before
            and sanitize_url(getattr(frame, "url", "") or "") == frame_url_before
        )
        if after is None or after <= before or not url_unchanged:
            raise BrowserOperationError(
                "WriteUnverified",
                "node addition could not be verified after Tab; the write may have occurred — do not repeat; inspect the diagram before any further attempt",
                action="diagram_add_child",
                tab_id=tab_id,
                title=await self._page_title(page),
                url=await self._page_url(page),
                frame_url=frame_url,
                write_attempted=True,
                verified=False,
                do_not_repeat=True,
                tab_pressed=True,
                nodes_before=before,
                nodes_after=after,
                added_nodes=(after - before) if after is not None else None,
                elapsed_ms=self._elapsed_ms(started),
            )
        return await self._target_state(
            page,
            tab_id,
            "diagram_add_child",
            started,
            clicked=True,
            pressed="Tab",
            frame_url=frame_url,
            nodes_before=before,
            nodes_after=after,
            added_nodes=after - before,
            verified=True,
        )


def _field_rejection(info: Any, name: str) -> str:
    if not isinstance(info, dict):
        return "text field could not be verified"
    tag = info.get("tag")
    field_type = info.get("type")
    if tag == "INPUT":
        if field_type not in {"text", "search"}:
            return "only plain text fields are allowed"
    elif tag != "TEXTAREA":
        return "only plain text fields are allowed"
    if info.get("disabled") or info.get("readOnly") or info.get("contentEditable"):
        return "text field is not editable"
    if info.get("hasSensitiveAttr"):
        return "sensitive fields are not allowed"
    combined = " ".join(
        str(info.get(key) or "")
        for key in (
            "name",
            "id",
            "placeholder",
            "ariaLabel",
            "autocomplete",
            "title",
            "labels",
        )
    )
    if _is_sensitive_text(name) or _is_sensitive_text(combined):
        return "sensitive fields are not allowed"
    return ""


def _button_rejection(info: Any, name: Any = None) -> str:
    if not isinstance(info, dict):
        return "button could not be verified"
    tag = info.get("tag")
    button_type = info.get("type") or ""
    role = str(info.get("role") or "").strip().lower()
    close_names = ("Close", "关闭")
    close_texts = ("×", "Close", "关闭")
    is_local_dialog_close = (
        button_type == ""
        and info.get("hasTypeAttr") is False
        and role == ""
        and isinstance(name, str)
        and name in close_names
        and info.get("ariaLabel") == name
        and info.get("name") == name
        and info.get("visibleText") in close_texts
        and info.get("hasForm") is True
        and info.get("formMatches") is True
        and info.get("formMethod") == "dialog"
        and info.get("formHasAction") is False
        and info.get("formHasTarget") is False
        and info.get("formInsideOpenDialog") is True
        and info.get("hasFormAttr") is False
        and info.get("hasFormAttrs") is False
    )
    if tag == "BUTTON":
        if button_type == "button":
            pass
        elif button_type == "" and not info.get("hasForm"):
            pass
        elif is_local_dialog_close:
            pass
        else:
            return "form submission buttons are not allowed"
    elif tag == "INPUT":
        if button_type != "button" or role == "link":
            return "only plain buttons are allowed"
    elif tag == "A":
        if role == "button":
            if not info.get("hasHref") or info.get("href") != "#":
                return "only anchors with href=# are allowed"
            if info.get("hasForm"):
                return "form submission buttons are not allowed"
            base_target = str(info.get("baseTarget") or "").strip().lower()
            if base_target and base_target != "_self":
                return "base target navigation is not allowed"
            base_href = str(info.get("baseHref") or "").strip()
            if info.get("hrefUnsafe") or (base_href and base_href != "#"):
                return "base href navigation is not allowed"
        elif (
            role == ""
            and info.get("hasChartActionClass")
            and not info.get("hasHref")
        ):
            if info.get("hasForm"):
                return "form submission buttons are not allowed"
        elif info.get("hasChartActionClass"):
            return "chart-action anchors must not have href or role"
        else:
            return "ordinary links are not allowed"
    elif tag == "H3":
        if role != "tab" or not info.get("hasAriaControls"):
            return "only plain buttons are allowed"
        if info.get("hasForm"):
            return "form elements are not allowed"
    else:
        return "only plain buttons are allowed"
    if info.get("disabled"):
        return "button is disabled"
    if info.get("hasFormAttrs"):
        return "form submission buttons are not allowed"
    if info.get("hasNavAttrs"):
        return "navigation attributes are not allowed"
    if tag != "A" and info.get("hasHref"):
        return "navigation attributes are not allowed"
    return ""
