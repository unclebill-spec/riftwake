// Network-first same-origin GET cache. Install reads precache.json (cache:'reload') and stores
// that list plus ./ and index.html with concurrency 6. One miss never fails install; a second
// pass retries whatever is still absent. Activate copies older riftwake-app-* entries forward
// only when this cache lacks them, deletes those caches, then claims clients.
// A Range request whose full 200 is already cached is answered here (206 or 416). A miss goes
// to the network. Non-GET and /api/ are never handled, so they are never cached.
const CACHE = 'riftwake-app-v1-__BUILD__';
const PREFIX = 'riftwake-app-';
const MAX_BYTES = 12 * 1024 * 1024;
const PRECACHE_CONCURRENCY = 6;

function tooBig(res) {
  const n = Number(res.headers.get('content-length'));
  return Number.isFinite(n) && n > MAX_BYTES;
}

function storable(res) {
  return !!(res && res.status === 200 && res.type !== 'opaque' && !res.redirected && !tooBig(res));
}

function isApi(url) {
  const path = url.pathname || '';
  return path === '/api' || path.endsWith('/api') || path.includes('/api/');
}

function canonical(input) {
  const url = new URL(input, self.registration.scope);
  url.hash = '';
  url.search = '';
  return url;
}

function contentType(res, url) {
  const raw = res && res.headers ? (res.headers.get('content-type') || '') : '';
  const base = raw.split(';')[0].trim().toLowerCase();
  if (base && base !== 'application/octet-stream') return base;
  const path = (url.pathname || '').toLowerCase();
  if (path.endsWith('.js') || path.endsWith('.mjs')) return 'text/javascript';
  if (path.endsWith('.css')) return 'text/css';
  if (path.endsWith('.html')) return 'text/html';
  if (path.endsWith('.json')) return 'application/json';
  if (path.endsWith('.svg')) return 'image/svg+xml';
  if (path.endsWith('.png')) return 'image/png';
  if (path.endsWith('.woff2')) return 'font/woff2';
  if (path.endsWith('.txt')) return 'text/plain';
  return base || 'application/octet-stream';
}

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(precacheAll());
});

async function precacheAll() {
  try {
    const cache = await caches.open(CACHE);
    const paths = dedupe(await loadPrecacheList());
    await runPool(paths, PRECACHE_CONCURRENCY, (path) => putFresh(cache, path));
    const missing = [];
    for (const path of paths) {
      try {
        if (!(await cache.match(canonical(path), { ignoreSearch: true }))) missing.push(path);
      } catch (err) {
        missing.push(path);
      }
    }
    await runPool(missing, PRECACHE_CONCURRENCY, (path) => putFresh(cache, path));
  } catch (err) {
    console.warn('precache failed', err);
  }
}

async function loadPrecacheList() {
  const list = ['./', 'index.html'];
  try {
    const res = await fetch(new URL('precache.json', self.registration.scope), { cache: 'reload' });
    if (!res.ok) {
      console.warn('precache.json failed', res.status);
      return list;
    }
    const data = await res.json();
    const urls = Array.isArray(data) ? data : (data && Array.isArray(data.urls) ? data.urls : null);
    if (!urls) {
      console.warn('precache.json failed', 'missing urls');
      return list;
    }
    for (const entry of urls) {
      if (typeof entry === 'string' && entry) list.push(entry);
    }
  } catch (err) {
    console.warn('precache.json failed', err);
  }
  return list;
}

function dedupe(paths) {
  const seen = new Set();
  const out = [];
  for (const path of paths) {
    let href;
    try {
      href = canonical(path).href;
    } catch (err) {
      console.warn('precache bad url', path, err);
      continue;
    }
    if (seen.has(href)) continue;
    seen.add(href);
    out.push(path);
  }
  return out;
}

async function runPool(items, limit, worker) {
  if (!items.length) return;
  let cursor = 0;
  const n = Math.max(1, Math.min(limit, items.length));
  async function next() {
    while (cursor < items.length) {
      const path = items[cursor++];
      try {
        await worker(path);
      } catch (err) {
        console.warn('precache failed', path, err);
      }
    }
  }
  await Promise.all(Array.from({ length: n }, next));
}

async function putFresh(cache, path) {
  let url;
  try {
    url = canonical(path);
  } catch (err) {
    console.warn('precache failed', path, err);
    return;
  }
  if (url.origin !== self.location.origin) {
    console.warn('precache skip', url.href);
    return;
  }
  try {
    const res = await fetch(url, { cache: 'reload' });
    if (res.status === 206 || !storable(res)) {
      console.warn('precache failed', url.href, res.status);
      return;
    }
    await cache.put(url, res);
  } catch (err) {
    console.warn('precache failed', url.href, err);
  }
}

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    try {
      const cache = await caches.open(CACHE);
      const names = await caches.keys();
      for (const name of names) {
        if (name === CACHE || name.indexOf(PREFIX) !== 0) continue;
        try {
          const prev = await caches.open(name);
          const reqs = await prev.keys();
          for (const req of reqs) {
            try {
              if (await cache.match(req)) continue;
              const res = await prev.match(req);
              if (res && res.status === 200) await cache.put(req, res);
            } catch (err) {}
          }
          await caches.delete(name);
        } catch (err) {}
      }
    } catch (err) {}
    await self.clients.claim();
  })());
});

function cachedNav(req) {
  return caches.match(req, { ignoreSearch: true }).then((hit) => {
    if (hit) return hit;
    if (req.mode !== 'navigate') return Response.error();
    const scope = self.registration.scope;
    return caches.match(new URL('./', scope).href, { ignoreSearch: true }).then((root) => root
      || caches.match(new URL('index.html', scope).href, { ignoreSearch: true })).then((doc) => doc || Response.error());
  }).catch(() => Response.error());
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try { url = new URL(req.url); } catch (err) { return; }
  if (url.origin !== self.location.origin) return;
  if (isApi(url)) return;

  const range = req.headers.get('range');
  if (range) {
    event.respondWith(rangeResponse(req, range));
    return;
  }

  // A failed revalidation while offline can surface as ERR_FAILED even when the body is cached.
  if (self.navigator.onLine === false) {
    event.respondWith(cachedNav(req));
    return;
  }

  let saved = Promise.resolve();
  const responded = fetch(req).then((res) => {
    if (storable(res)) {
      const copy = res.clone();
      const key = req.mode === 'navigate' ? new Request(url.href) : req;
      saved = caches.open(CACHE).then((cache) => cache.put(key, copy)).catch(() => {});
    }
    return res;
  }).catch(() => cachedNav(req));
  event.respondWith(responded);
  event.waitUntil(responded.then(() => saved).catch(() => {}));
});

// Cache hit: slice the stored 200. Cache miss: the original Range request, unchanged.
async function rangeResponse(req, range) {
  try {
    const cache = await caches.open(CACHE);
    // Match a URL, not the Range request. Chrome will not pair a Range request with a cached 200.
    const hit = await cache.match(canonical(req.url), { ignoreSearch: true });
    if (hit && hit.status === 200) return await rangedFrom(hit, range, canonical(req.url));
  } catch (err) {}
  return fetch(req);
}

// bytes=start-end, bytes=start-, bytes=-suffix. End is inclusive and clamped to size-1.
function parseByteRange(header, size) {
  if (!header || size < 0) return null;
  const match = /^bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$/i.exec(String(header).trim());
  if (!match || size === 0) return null;
  const startText = match[1];
  const endText = match[2];
  if (startText === '' && endText === '') return null;
  if (startText === '') {
    const suffix = parseInt(endText, 10);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    const start = suffix >= size ? 0 : size - suffix;
    return { start: start, end: size - 1 };
  }
  const start = parseInt(startText, 10);
  if (!Number.isFinite(start) || start < 0 || start >= size) return null;
  let end = endText === '' ? size - 1 : parseInt(endText, 10);
  if (!Number.isFinite(end) || end < start) return null;
  if (end > size - 1) end = size - 1;
  return { start: start, end: end };
}

async function rangedFrom(res, rangeHeader, url) {
  const blob = await res.blob();
  const size = blob.size;
  const parsed = parseByteRange(rangeHeader, size);
  if (!parsed) {
    return new Response(null, {
      status: 416,
      statusText: 'Range Not Satisfiable',
      headers: { 'Content-Range': 'bytes */' + size },
    });
  }
  const part = blob.slice(parsed.start, parsed.end + 1);
  const headers = new Headers();
  headers.set('Content-Type', contentType(res, url));
  headers.set('Content-Length', String(part.size));
  headers.set('Content-Range', 'bytes ' + parsed.start + '-' + parsed.end + '/' + size);
  headers.set('Accept-Ranges', 'bytes');
  return new Response(part, { status: 206, statusText: 'Partial Content', headers });
}
