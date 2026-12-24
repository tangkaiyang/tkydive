// Pure DOM helpers for the tkydive companion extension.
// The functions passed to chrome.scripting.executeScript (inspectPage,
// resolveFollowLink, scrollPage, waitForVisibleText) are self-contained because
// Chrome serializes only the function source into the isolated page world.

export const LIMITS = Object.freeze({
  MAX_TITLE_CHARS: 200,
  MAX_NAME_CHARS: 200,
  MAX_URL_CHARS: 1024,
  MAX_LINKS: 30,
  MAX_BUTTONS: 30,
  MAX_SCAN: 300,
  MAX_SCROLL_STEPS: 3,
  MAX_SCROLL_PX: 2400,
});

export function cleanText(value, limit = LIMITS.MAX_NAME_CHARS) {
  if (typeof value !== 'string') return '';
  let out = '';
  const input = value.slice(0, 4096);
  for (let i = 0; i < input.length; i++) {
    const code = input.charCodeAt(i);
    out += code < 32 || code === 127 ? ' ' : input[i];
  }
  return out.replace(/\s+/g, ' ').trim().slice(0, limit);
}

export function sanitizeUrl(value, maxChars = LIMITS.MAX_URL_CHARS) {
  if (typeof value !== 'string' || !value) return '';
  let parsed;
  try {
    parsed = new URL(value);
  } catch (error) {
    return '';
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
  if (!parsed.hostname) return '';
  parsed.username = '';
  parsed.password = '';
  parsed.search = '';
  parsed.hash = '';
  let out = parsed.href;
  if (out.length > maxChars) {
    out = out.slice(0, Math.max(0, maxChars - 3)) + '...';
  }
  return out;
}

export function originOf(value) {
  if (typeof value !== 'string' || !value) return '';
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    if (!parsed.hostname) return '';
    return parsed.origin;
  } catch (error) {
    return '';
  }
}

export function isVisible(el) {
  if (!el || typeof el.getBoundingClientRect !== 'function') return false;
  let rect;
  try {
    rect = el.getBoundingClientRect();
  } catch (error) {
    return false;
  }
  if (!rect || !(rect.width > 0) || !(rect.height > 0)) return false;
  try {
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
      return false;
    }
    if (style.opacity !== undefined && Number(style.opacity) === 0) return false;
  } catch (error) {
    return false;
  }
  return true;
}

export function linkName(el) {
  if (!el) return '';
  let raw = '';
  try {
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria && aria.trim()) {
      raw = aria;
    } else if (typeof el.innerText === 'string' && el.innerText.trim()) {
      raw = el.innerText;
    } else if (typeof el.textContent === 'string' && el.textContent.trim()) {
      raw = el.textContent;
    } else {
      const title = el.getAttribute && el.getAttribute('title');
      if (title && title.trim()) {
        raw = title;
      } else if (el.querySelector) {
        const img = el.querySelector('img[alt]');
        if (img) {
          const alt = img.getAttribute('alt');
          if (alt && alt.trim()) raw = alt;
        }
      }
    }
    if (!raw && el.tagName === 'INPUT') {
      const type = (el.getAttribute('type') || '').toLowerCase();
      if (type === 'button' || type === 'submit' || type === 'reset') {
        const label = el.getAttribute('value');
        if (label && label.trim()) raw = label;
      }
    }
  } catch (error) {
    return '';
  }
  return cleanText(raw, LIMITS.MAX_NAME_CHARS);
}

export function inspectPage(options = {}) {
  const MAX_TITLE = 200;
  const MAX_NAME = 200;
  const MAX_URL = 1024;
  const MAX_LINKS = 30;
  const MAX_BUTTONS = 30;
  const MAX_SCAN = 300;
  const clean = (value, limit) => {
    if (typeof value !== 'string') return '';
    let out = '';
    const input = value.slice(0, 4096);
    for (let i = 0; i < input.length; i++) {
      const code = input.charCodeAt(i);
      out += code < 32 || code === 127 ? ' ' : input[i];
    }
    return out.replace(/\s+/g, ' ').trim().slice(0, limit);
  };
  const safeUrl = (value) => {
    if (typeof value !== 'string' || !value) return '';
    let parsed;
    try {
      parsed = new URL(value);
    } catch (error) {
      return '';
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    if (!parsed.hostname) return '';
    parsed.username = '';
    parsed.password = '';
    parsed.search = '';
    parsed.hash = '';
    let out = parsed.href;
    if (out.length > MAX_URL) out = out.slice(0, Math.max(0, MAX_URL - 3)) + '...';
    return out;
  };
  const visible = (el) => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    let rect;
    try {
      rect = el.getBoundingClientRect();
    } catch (error) {
      return false;
    }
    if (!rect || !(rect.width > 0) || !(rect.height > 0)) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        return false;
      }
      if (style.opacity !== undefined && Number(style.opacity) === 0) return false;
    } catch (error) {
      return false;
    }
    return true;
  };
  const nameOf = (el) => {
    if (!el) return '';
    let raw = '';
    try {
      const aria = el.getAttribute && el.getAttribute('aria-label');
      if (aria && aria.trim()) {
        raw = aria;
      } else if (typeof el.innerText === 'string' && el.innerText.trim()) {
        raw = el.innerText;
      } else if (typeof el.textContent === 'string' && el.textContent.trim()) {
        raw = el.textContent;
      } else {
        const title = el.getAttribute && el.getAttribute('title');
        if (title && title.trim()) {
          raw = title;
        } else if (el.querySelector) {
          const img = el.querySelector('img[alt]');
          if (img) {
            const alt = img.getAttribute('alt');
            if (alt && alt.trim()) raw = alt;
          }
        }
      }
      if (!raw && el.tagName === 'INPUT') {
        const type = (el.getAttribute('type') || '').toLowerCase();
        if (type === 'button' || type === 'submit' || type === 'reset') {
          const label = el.getAttribute('value');
          if (label && label.trim()) raw = label;
        }
      }
    } catch (error) {
      return '';
    }
    return clean(raw, MAX_NAME);
  };
  const limitValue = Number(options && options.limit);
  const scanValue = Number(options && options.scan);
  const linkLimit = Number.isFinite(limitValue) && limitValue > 0 ? Math.min(limitValue, MAX_LINKS) : MAX_LINKS;
  const buttonLimit = Number.isFinite(limitValue) && limitValue > 0 ? Math.min(limitValue, MAX_BUTTONS) : MAX_BUTTONS;
  const scanLimit = Number.isFinite(scanValue) && scanValue > 0 ? Math.min(scanValue, MAX_SCAN) : MAX_SCAN;
  const base = document.baseURI || location.href;
  const collect = (selector, isLink, limit) => {
    const items = [];
    let nodes;
    try {
      nodes = document.querySelectorAll(selector);
    } catch (error) {
      return { items, truncated: false };
    }
    const max = Math.min(nodes.length, scanLimit);
    let truncated = nodes.length > max;
    for (let i = 0; i < max && items.length < limit; i++) {
      const el = nodes[i];
      if (!visible(el)) continue;
      const name = nameOf(el);
      if (!isLink) {
        if (name) items.push(name);
        continue;
      }
      let href = null;
      try {
        const raw = el.getAttribute('href');
        if (raw !== null) {
          const download = !!(el.hasAttribute && el.hasAttribute('download'));
          if (!download) {
            let resolved = '';
            try {
              resolved = new URL(raw.trim(), base).href;
            } catch (error) {
              resolved = '';
            }
            const safe = safeUrl(resolved);
            if (safe) href = safe;
          }
        }
      } catch (error) {
        href = null;
      }
      if (!name && href === null) continue;
      items.push({ name: name || href || '', url: href });
    }
    if (items.length >= limit && max > limit) truncated = true;
    return { items, truncated };
  };
  const links = collect('a[href], [role="link"]', true, linkLimit);
  const buttons = collect(
    'button, [role="button"], input[type="button"], input[type="submit"], input[type="reset"]',
    false,
    buttonLimit
  );
  return {
    title: clean(document.title, MAX_TITLE),
    url: safeUrl(location.href),
    links: links.items,
    buttons: buttons.items,
    truncated: links.truncated || buttons.truncated,
  };
}

export function resolveFollowLink(name) {
  const MAX_NAME = 200;
  const MAX_SCAN = 300;
  const clean = (value, limit) => {
    if (typeof value !== 'string') return '';
    let out = '';
    const input = value.slice(0, 4096);
    for (let i = 0; i < input.length; i++) {
      const code = input.charCodeAt(i);
      out += code < 32 || code === 127 ? ' ' : input[i];
    }
    return out.replace(/\s+/g, ' ').trim().slice(0, limit);
  };
  const visible = (el) => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    let rect;
    try {
      rect = el.getBoundingClientRect();
    } catch (error) {
      return false;
    }
    if (!rect || !(rect.width > 0) || !(rect.height > 0)) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style) return false;
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        return false;
      }
      if (style.opacity !== undefined && Number(style.opacity) === 0) return false;
    } catch (error) {
      return false;
    }
    return true;
  };
  const nameOf = (el) => {
    if (!el) return '';
    let raw = '';
    try {
      const aria = el.getAttribute && el.getAttribute('aria-label');
      if (aria && aria.trim()) {
        raw = aria;
      } else if (typeof el.innerText === 'string' && el.innerText.trim()) {
        raw = el.innerText;
      } else if (typeof el.textContent === 'string' && el.textContent.trim()) {
        raw = el.textContent;
      } else {
        const title = el.getAttribute && el.getAttribute('title');
        if (title && title.trim()) {
          raw = title;
        } else if (el.querySelector) {
          const img = el.querySelector('img[alt]');
          if (img) {
            const alt = img.getAttribute('alt');
            if (alt && alt.trim()) raw = alt;
          }
        }
      }
    } catch (error) {
      return '';
    }
    return clean(raw, MAX_NAME);
  };
  const targetName = clean(name, MAX_NAME);
  if (!targetName) return { error: 'ValidationError' };
  let current;
  try {
    current = new URL(location.href);
  } catch (error) {
    return { error: 'InvalidPage' };
  }
  if (current.protocol !== 'http:' && current.protocol !== 'https:') {
    return { error: 'InvalidPage' };
  }
  if (!current.hostname) return { error: 'InvalidPage' };
  let nodes;
  try {
    nodes = document.querySelectorAll('a[href]');
  } catch (error) {
    return { error: 'InvalidPage' };
  }
  if (nodes.length > MAX_SCAN) return { error: 'PageTooLarge' };
  const matches = [];
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    if (!visible(el)) continue;
    if (nameOf(el) !== targetName) continue;
    matches.push(el);
  }
  if (matches.length === 0) return { error: 'LinkNotFound' };
  if (matches.length > 1) return { error: 'AmbiguousLink' };
  const el = matches[0];
  try {
    if (el.hasAttribute && el.hasAttribute('download')) return { error: 'DownloadBlocked' };
    const target = (el.getAttribute('target') || '').trim().toLowerCase();
    if (target && target !== '_self') return { error: 'InvalidLink' };
    const href = el.getAttribute('href');
    if (!href || !href.trim()) return { error: 'InvalidLink' };
    let resolved;
    try {
      resolved = new URL(href.trim(), document.baseURI || location.href);
    } catch (error) {
      return { error: 'InvalidLink' };
    }
    if (resolved.protocol !== 'http:' && resolved.protocol !== 'https:') {
      return { error: 'InvalidLink' };
    }
    if (!resolved.hostname || resolved.username || resolved.password) {
      return { error: 'InvalidLink' };
    }
    if (resolved.origin !== current.origin) return { error: 'CrossOriginLink' };
    return { url: resolved.href, title: clean(document.title, 200) };
  } catch (error) {
    return { error: 'InvalidLink' };
  }
}

export function scrollPage(direction, steps) {
  const MAX_STEPS = 3;
  const MAX_SCROLL = 2400;
  const clean = (value, limit) => {
    if (typeof value !== 'string') return '';
    let out = '';
    const input = value.slice(0, 4096);
    for (let i = 0; i < input.length; i++) {
      const code = input.charCodeAt(i);
      out += code < 32 || code === 127 ? ' ' : input[i];
    }
    return out.replace(/\s+/g, ' ').trim().slice(0, limit);
  };
  const safeUrl = (value) => {
    if (typeof value !== 'string' || !value) return '';
    let parsed;
    try {
      parsed = new URL(value);
    } catch (error) {
      return '';
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    if (!parsed.hostname) return '';
    parsed.username = '';
    parsed.password = '';
    parsed.search = '';
    parsed.hash = '';
    return parsed.href.slice(0, 1024);
  };
  const dir = direction === 'up' ? -1 : direction === 'down' ? 1 : 0;
  if (!dir || !Number.isInteger(steps) || steps < 1 || steps > MAX_STEPS) {
    return { error: 'ValidationError' };
  }
  const viewport = Math.max(0, Number(window.innerHeight) || 0);
  const delta = Math.min(Math.max(Math.round(viewport * 0.8) * steps, 1), MAX_SCROLL);
  try {
    window.scrollBy(0, dir * delta);
  } catch (error) {
    return { error: 'ScriptError' };
  }
  const doc = document.documentElement;
  const scrollHeight = Math.max(
    Number(doc && doc.scrollHeight) || 0,
    Number(document.body && document.body.scrollHeight) || 0
  );
  const innerHeight = Math.max(0, Number(window.innerHeight) || 0);
  const scrollY = Math.max(0, Math.round(Number(window.scrollY || window.pageYOffset) || 0));
  return {
    title: clean(document.title, 200),
    url: safeUrl(location.href),
    scroll_y: scrollY,
    at_top: scrollY <= 0,
    at_bottom: innerHeight > 0 && scrollHeight > 0 && scrollY + innerHeight >= scrollHeight - 1,
  };
}

export async function waitForVisibleText(text, timeoutMs) {
  const clean = (value, limit) => {
    if (typeof value !== 'string') return '';
    let out = '';
    const input = value.slice(0, 4096);
    for (let i = 0; i < input.length; i++) {
      const code = input.charCodeAt(i);
      out += code < 32 || code === 127 ? ' ' : input[i];
    }
    return out.replace(/\s+/g, ' ').trim().slice(0, limit);
  };
  const safeUrl = (value) => {
    if (typeof value !== 'string' || !value) return '';
    let parsed;
    try {
      parsed = new URL(value);
    } catch (error) {
      return '';
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    if (!parsed.hostname) return '';
    parsed.username = '';
    parsed.password = '';
    parsed.search = '';
    parsed.hash = '';
    return parsed.href.slice(0, 1024);
  };
  const target = typeof text === 'string' ? text : '';
  const normalizedTarget = target.replace(/\s+/g, ' ').trim();
  const limitMs = Math.min(Math.max(Number(timeoutMs) || 0, 0), 5000);
  const deadline = Date.now() + limitMs;
  const state = () => ({
    title: clean(document.title, 200),
    url: safeUrl(location.href),
  });
  if (!normalizedTarget) return { ...state(), found: false };
  const check = () => {
    try {
      const body = document.body;
      if (!body) return false;
      const content =
        typeof body.innerText === 'string' ? body.innerText : typeof body.textContent === 'string' ? body.textContent : '';
      if (content.includes(target)) return true;
      return content
        .slice(0, 2_000_000)
        .replace(/\s+/g, ' ')
        .includes(normalizedTarget);
    } catch (error) {
      return false;
    }
  };
  while (true) {
    if (check()) return { ...state(), found: true };
    const remaining = deadline - Date.now();
    if (remaining <= 0) return { ...state(), found: false };
    await new Promise((resolve) => setTimeout(resolve, Math.min(100, remaining)));
  }
}
