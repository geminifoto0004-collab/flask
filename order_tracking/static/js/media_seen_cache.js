(() => {
  'use strict';
  const STORAGE_KEY = 'tracking_media_seen_v2';
  const TTL_MS = 7 * 24 * 60 * 60 * 1000;
  const MAX_ITEMS = 1200;
  const SEEN_MARGIN = '3000px 0px';
  let cache = null;
  let seenObserver = null;
  let mutationObserver = null;

  function hash(text) {
    let h = 2166136261;
    for (let i = 0; i < text.length; i += 1) {
      h ^= text.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
  }

  function canonical(rawUrl) {
    const raw = String(rawUrl || '').trim();
    if (!raw) return '';
    try {
      const url = new URL(raw, window.location.href);
      const keep = ['v', 'preview', 'sha', 'rev', 'version', 'etag'];
      const stable = new URLSearchParams();
      keep.forEach(key => {
        const value = url.searchParams.get(key);
        if (value) stable.set(key, value);
      });
      const query = stable.toString();
      return url.origin + url.pathname + (query ? '?' + query : '');
    } catch (_) {
      return raw;
    }
  }

  function keyFor(rawUrl) {
    const value = canonical(rawUrl);
    return value ? hash(value) : '';
  }

  function persist() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(cache || {})); } catch (_) {}
  }

  function prune(save = true) {
    const data = cache || {};
    const cutoff = Date.now() - TTL_MS;
    for (const [key, value] of Object.entries(data)) {
      if (!Number.isFinite(Number(value)) || Number(value) < cutoff) delete data[key];
    }
    const entries = Object.entries(data);
    if (entries.length > MAX_ITEMS) {
      entries.sort((a, b) => Number(b[1]) - Number(a[1]));
      for (const [key] of entries.slice(MAX_ITEMS)) delete data[key];
    }
    if (save) persist();
  }

  function read() {
    if (cache) return cache;
    cache = {};
    try {
      const parsed = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) cache = parsed;
    } catch (_) {}
    prune(false);
    return cache;
  }

  function has(rawUrl) {
    const key = keyFor(rawUrl);
    if (!key) return false;
    const data = read();
    const stamp = Number(data[key] || 0);
    if (!stamp || Date.now() - stamp > TTL_MS) {
      if (stamp) { delete data[key]; persist(); }
      return false;
    }
    return true;
  }

  function mark(rawUrl) {
    const key = keyFor(rawUrl);
    if (!key) return;
    const data = read();
    data[key] = Date.now();
    if (Object.keys(data).length > MAX_ITEMS + 50) prune(false);
    persist();
  }

  function imageUrl(img) {
    return String(img?.dataset?.src || img?.getAttribute?.('src') || '').trim();
  }

  function watch(img, rawUrl) {
    if (!img) return;
    const url = String(rawUrl || imageUrl(img)).trim();
    if (!url) return;
    if (img.__trackingSeenWatchUrl !== url) {
      img.__trackingSeenWatchUrl = url;
      img.addEventListener('load', () => mark(url), {once: true});
    }
    if (img.complete && img.naturalWidth > 0) mark(url);
  }

  function load(img, rawUrl) {
    if (!img) return false;
    const url = String(rawUrl || img.dataset?.src || '').trim();
    if (!url) return false;
    const seen = has(url);
    if (seen) img.loading = 'eager';
    watch(img, url);
    if (!img.getAttribute('src')) img.src = url;
    img.removeAttribute('data-src');
    seenObserver?.unobserve(img);
    return seen;
  }

  function ensureSeenObserver() {
    if (seenObserver || !('IntersectionObserver' in window)) return;
    seenObserver = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const img = entry.target;
        seenObserver.unobserve(img);
        if (!img.getAttribute('src') && img.dataset?.src) load(img, img.dataset.src);
      }
    }, {root: null, rootMargin: SEEN_MARGIN, threshold: 0.01});
  }

  function register(img) {
    if (!img || img.tagName !== 'IMG') return;
    const url = imageUrl(img);
    if (!url) return;
    watch(img, url);
    if (img.getAttribute('src') || !img.dataset?.src || !has(url)) return;
    img.loading = 'eager';
    ensureSeenObserver();
    if (seenObserver) seenObserver.observe(img);
    else load(img, url);
  }

  function prime(root = document) {
    if (!root) return;
    if (root.tagName === 'IMG') register(root);
    root.querySelectorAll?.('img')?.forEach(register);
  }

  function start() {
    prime(document);
    if (!('MutationObserver' in window) || mutationObserver) return;
    mutationObserver = new MutationObserver(records => {
      for (const record of records) {
        if (record.type === 'attributes') {
          register(record.target);
          continue;
        }
        record.addedNodes.forEach(node => {
          if (node?.nodeType !== 1) return;
          if (node.tagName === 'IMG') register(node);
          node.querySelectorAll?.('img')?.forEach(register);
        });
      }
    });
    mutationObserver.observe(document.documentElement, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ['src', 'data-src']
    });
  }

  window.addEventListener('storage', event => {
    if (event.key === STORAGE_KEY) cache = null;
  });

  window.MediaSeenCache = {has, mark, watch, load, prime};

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, {once: true});
  } else {
    start();
  }
})();