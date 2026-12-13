#!/usr/bin/env python3
"""Offline reload check for the Riftwake static shell.

Builds a temp copy (or serves --dist), hosts dist at /riftwake/ over HTTPS with
Cache-Control: no-store and real byte ranges, then asserts the service worker
precaches every manifest URL, controls an offline reload, and slices a cached
JS asset (206 / 416 / 200).
"""
import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROME = "/usr/bin/google-chrome"
CHROME_ARGS = [
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--ignore-certificate-errors",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]
FORBIDDEN_PORTS = (8080, 8791)
EXTRA_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".png": "image/png",
    ".html": "text/html",
    ".txt": "text/plain",
}

# GameApp starts the loop in the mount effect: it sets window.__controlsTest, sizes the
# stage canvas, and renderGame fills it (#0c0e12 plus menu lights). The menu heading is
# the DOM half of that same first screen. No game code is required to change.
READY_JS = """() => {
  const heading = document.querySelector("h1");
  if (!heading || !/riftwake/i.test(heading.textContent || "")) return false;
  if (!window.__controlsTest || typeof window.__controlsTest.getYaw !== "function") return false;
  const canvas = document.querySelector(".rift-stage canvas");
  if (!canvas || canvas.width < 2 || canvas.height < 2) return false;
  const ctx = canvas.getContext("2d");
  if (!ctx) return false;
  let data;
  try {
    data = ctx.getImageData(0, 0, Math.min(canvas.width, 80), Math.min(canvas.height, 48)).data;
  } catch (err) {
    return false;
  }
  for (let i = 0; i < data.length; i += 16) {
    if (data[i + 3] > 0 && (data[i] | data[i + 1] | data[i + 2]) > 0) return true;
  }
  return false;
}"""

RANGE_JS = """async (url) => {
  const take = async (headers) => {
    const res = await fetch(url, headers ? { headers } : {});
    const buf = new Uint8Array(await res.arrayBuffer());
    return {
      status: res.status,
      cr: res.headers.get("Content-Range"),
      ar: res.headers.get("Accept-Ranges"),
      ct: res.headers.get("Content-Type"),
      cl: res.headers.get("Content-Length"),
      len: buf.length,
      head: Array.from(buf.slice(0, 1024)),
    };
  };
  const partial = await take({ Range: "bytes=0-1023" });
  const full = await take(null);
  const badRes = await fetch(url, { headers: { Range: "bytes=999999999-" } });
  let badLen = 0;
  try { badLen = (await badRes.arrayBuffer()).byteLength; } catch (err) { badLen = -1; }
  return {
    partial,
    full,
    bad: { status: badRes.status, cr: badRes.headers.get("Content-Range"), len: badLen },
  };
}"""

CACHE_JS = """async (expected) => {
  const keys = await caches.keys();
  const names = keys.filter((key) => key.startsWith("riftwake-app-v1-"));
  const name = names[0] || "";
  if (!name) {
    return { keys, names, name, entries: 0, total: expected.length, present: 0, missing: expected.slice() };
  }
  const cache = await caches.open(name);
  const reqs = await cache.keys();
  const have = new Set();
  for (const req of reqs) {
    const url = new URL(req.url);
    let path = decodeURIComponent(url.pathname);
    if (path.startsWith("/riftwake/")) path = path.slice("/riftwake/".length);
    else if (path === "/riftwake") path = "";
    have.add(path);
  }
  const missing = expected.filter((item) => !have.has(item));
  return {
    keys,
    names,
    name,
    entries: reqs.length,
    total: expected.length,
    present: expected.length - missing.length,
    missing,
  };
}"""


class RangeHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def guess_type(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext in EXTRA_TYPES:
            return EXTRA_TYPES[ext]
        return super().guess_type(path)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    def do_GET(self):
        if not self.headers.get("Range"):
            return super().do_GET()
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            return super().do_GET()
        if not os.path.isfile(path):
            self.send_error(404)
            return
        try:
            size = os.path.getsize(path)
            parsed = parse_range(self.headers.get("Range"), size)
        except OSError:
            self.send_error(404)
            return
        if parsed is None:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.send_header("Content-Type", self.guess_type(path))
            self.end_headers()
            self.wfile.write(b"")
            return
        start, end = parsed
        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def parse_range(header, size):
    if header is None or size <= 0:
        return None
    text = header.strip()
    if not text.lower().startswith("bytes="):
        return None
    spec = text.split("=", 1)[1].strip()
    if "," in spec or "-" not in spec:
        return None
    start_text, end_text = spec.split("-", 1)
    start_text = start_text.strip()
    end_text = end_text.strip()
    if start_text == "" and end_text == "":
        return None
    if start_text == "":
        suffix = int(end_text)
        if suffix <= 0:
            return None
        start = 0 if suffix >= size else size - suffix
        return start, size - 1
    start = int(start_text)
    if start < 0 or start >= size:
        return None
    end = size - 1 if end_text == "" else int(end_text)
    if end < start:
        return None
    if end > size - 1:
        end = size - 1
    return start, end


def make_cert(directory):
    key = os.path.join(directory, "key.pem")
    cert = os.path.join(directory, "cert.pem")
    conf = os.path.join(directory, "openssl.cnf")
    with open(conf, "w", encoding="utf-8") as fh:
        fh.write(
            "[req]\n"
            "distinguished_name=req_dn\n"
            "x509_extensions=v3\n"
            "prompt=no\n"
            "[req_dn]\n"
            "CN=127.0.0.1\n"
            "[v3]\n"
            "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
            "basicConstraints=CA:FALSE\n"
            "keyUsage=digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
        )
    subprocess.check_call(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", key, "-out", cert, "-days", "1", "-nodes",
            "-config", conf,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


def free_port():
    for _ in range(30):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        if port not in FORBIDDEN_PORTS:
            return port
    raise SystemExit("no free port")


def start_server(dist):
    www = tempfile.mkdtemp(prefix="riftwake-www-")
    os.symlink(os.path.abspath(dist), os.path.join(www, "riftwake"))
    port = free_port()
    handler = lambda *args, **kwargs: RangeHandler(*args, directory=www, **kwargs)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.handle_error = lambda *args: None
    httpd.daemon_threads = True
    cert_dir = tempfile.mkdtemp(prefix="riftwake-sw-cert-")
    cert, key = make_cert(cert_dir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, name="riftwake-https", daemon=True)
    thread.start()
    return httpd, thread, port, [www, cert_dir]


def stop_server(httpd, thread):
    if httpd is None:
        return
    httpd.shutdown()
    httpd.server_close()
    if thread is not None:
        thread.join(timeout=5)


def stage_and_build():
    tmp = tempfile.mkdtemp(prefix="riftwake-build-")
    def ignore(path, names):
        if os.path.abspath(path) == os.path.abspath(ROOT):
            return {"node_modules", "dist", ".git", ".buildlogs"}
        return set()
    shutil.copytree(ROOT, tmp, ignore=ignore, dirs_exist_ok=True)
    os.symlink(os.path.join(ROOT, "node_modules"), os.path.join(tmp, "node_modules"))
    print("building temp copy " + tmp, flush=True)
    try:
        subprocess.check_call(["npm", "run", "build"], cwd=tmp)
    except subprocess.CalledProcessError as err:
        print("FAIL npm run build %s" % err, flush=True)
        raise SystemExit(1)
    return os.path.join(tmp, "dist"), [tmp]


def entry_js(dist):
    html = open(os.path.join(dist, "index.html"), encoding="utf-8").read()
    match = re.search(r"""(?:/riftwake/)?assets/([^"'?\s>]+\.js)""", html)
    if not match:
        raise SystemExit("dist/index.html has no assets/*.js script")
    return "assets/" + match.group(1)


def file_head(path, length):
    with open(path, "rb") as fh:
        return list(fh.read(length))


def main():
    parser = argparse.ArgumentParser(description="Riftwake offline service worker check")
    parser.add_argument("--dist", help="serve this dist/ instead of building a temp copy")
    args = parser.parse_args()

    cleanup = []
    if args.dist:
        dist = os.path.abspath(args.dist)
    else:
        dist, cleanup = stage_and_build()
    if not os.path.isfile(os.path.join(dist, "index.html")):
        print("FAIL dist/index.html is missing", flush=True)
        raise SystemExit(1)

    fails = []
    passed = 0
    counts = {"precache_present": 0, "precache_total": 0}

    def check(name, cond, detail=""):
        nonlocal passed
        if cond:
            passed += 1
            print("PASS " + name, flush=True)
        else:
            print("FAIL " + name, flush=True)
            if detail:
                print(detail, flush=True)
            fails.append(name)
        return cond

    httpd = None
    thread = None
    browser = None
    context = None
    try:
        httpd, thread, port, server_dirs = start_server(dist)
        cleanup.extend(server_dirs)
        base = "https://127.0.0.1:%d/riftwake/" % port
        print("serving %s at %s" % (dist, base), flush=True)

        sw_text = open(os.path.join(dist, "sw.js"), encoding="utf-8").read()
        check(
            "dist/sw.js has a stamped cache name",
            "__BUILD__" not in sw_text and "riftwake-app-v1-" in sw_text,
        )
        precache_path = os.path.join(dist, "precache.json")
        precache_ok = os.path.isfile(precache_path)
        expected = []
        if precache_ok:
            with open(precache_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            expected = payload.get("urls") if isinstance(payload, dict) else None
            precache_ok = isinstance(expected, list) and len(expected) > 0
        check("precache.json exists", precache_ok, precache_path)
        if not precache_ok:
            return
        counts["precache_total"] = len(expected)

        js_rel = entry_js(dist)
        js_path = os.path.join(dist, js_rel)
        js_size = os.path.getsize(js_path)
        js_head = file_head(js_path, 1024)
        if js_size < 1024:
            check("assets js is at least 1024 bytes", False, "%s is %d bytes" % (js_rel, js_size))
            return

        box = {
            "on": False,
            "doc": 0,
            "offline_gen": None,
            "req_gen": {},
            "failed": [],
            "bad": [],
            "console": [],
            "page": [],
        }
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME, headless=True, args=CHROME_ARGS)
            context = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 720})
            page = context.new_page()
            page.set_default_timeout(120000)

            def on_nav(frame):
                if frame == page.main_frame:
                    box["doc"] += 1

            def on_request(req):
                gen = box["doc"]
                if box["offline_gen"] is not None and req.is_navigation_request() and gen < box["offline_gen"]:
                    gen = box["offline_gen"]
                box["req_gen"][id(req)] = gen

            def offline_req(req):
                return box["on"] and box["offline_gen"] is not None and box["req_gen"].get(id(req)) == box["offline_gen"]

            def on_fail(req):
                if offline_req(req):
                    box["failed"].append("%s %s %s" % (req.method, req.url, req.failure))

            def on_response(res):
                if offline_req(res.request) and res.status >= 400:
                    box["bad"].append("%s %s" % (res.status, res.url))

            def on_console(msg):
                if box["on"] and msg.type == "error":
                    box["console"].append(msg.text)

            def on_page(err):
                if box["on"]:
                    box["page"].append(str(err))

            page.on("framenavigated", on_nav)
            page.on("request", on_request)
            page.on("requestfailed", on_fail)
            page.on("response", on_response)
            page.on("console", on_console)
            page.on("pageerror", on_page)

            page.goto(base, wait_until="domcontentloaded", timeout=120000)
            try:
                page.wait_for_function("() => !!navigator.serviceWorker.controller", timeout=180000)
                controlled = True
            except Exception as err:
                state = ""
                try:
                    state = str(page.evaluate(
                        """() => navigator.serviceWorker.getRegistration().then((reg) => ({
                          controller: !!navigator.serviceWorker.controller,
                          installing: reg && reg.installing && reg.installing.state,
                          waiting: reg && reg.waiting && reg.waiting.state,
                          active: reg && reg.active && reg.active.state
                        }))"""
                    ))
                except Exception as inner:
                    state = str(inner)
                controlled = False
                check("service worker controls the page", False, "%s %s" % (err, state))
            if not controlled:
                return
            check("service worker controls the page", True)

            try:
                page.wait_for_function(READY_JS, timeout=20000)
                check("game canvas rendered", True)
            except Exception as err:
                diag = ""
                try:
                    diag = str(page.evaluate(
                        """() => ({
                          heading: (document.querySelector("h1") || {}).textContent || "",
                          controls: !!(window.__controlsTest && window.__controlsTest.getYaw),
                          canvas: (document.querySelector(".rift-stage canvas") || {}).width || 0
                        })"""
                    ))
                except Exception as inner:
                    diag = str(inner)
                check("game canvas rendered", False, "%s %s" % (err, diag))

            cached = page.evaluate(CACHE_JS, expected)
            counts["precache_present"] = cached.get("present") or 0
            counts["precache_total"] = cached.get("total") or len(expected)
            missing = cached.get("missing") or []
            print(
                "precache %d/%d in %s (cache entries %d, missing %d)"
                % (
                    counts["precache_present"],
                    counts["precache_total"],
                    cached.get("name") or "(none)",
                    cached.get("entries") or 0,
                    len(missing),
                ),
                flush=True,
            )
            name = cached.get("name") or ""
            check(
                "precache complete",
                counts["precache_present"] == counts["precache_total"]
                and counts["precache_total"] == len(expected)
                and not missing
                and len(cached.get("names") or []) == 1
                and re.fullmatch(r"riftwake-app-v1-[0-9a-f]{10}", name) is not None,
                "missing %s keys %s" % (missing[:40], cached.get("keys")),
            )

            context.set_offline(True)
            probe = page.evaluate(
                """async () => {
                  try {
                    const res = await fetch("/riftwake/__offline_probe_no_such_file__");
                    return { status: res.status, online: navigator.onLine };
                  } catch (err) {
                    return { error: String(err), online: navigator.onLine };
                  }
                }"""
            )
            check(
                "browser is offline before reload",
                (not probe.get("status")) and probe.get("online") is False,
                str(probe),
            )

            box["failed"].clear()
            box["bad"].clear()
            box["console"].clear()
            box["page"].clear()
            box["on"] = True
            box["offline_gen"] = box["doc"] + 1
            response = None
            try:
                response = page.reload(wait_until="domcontentloaded", timeout=120000)
            except Exception as err:
                check("offline reload navigated", False, str(err))
            else:
                check("offline reload navigated", response is not None, str(response))

            try:
                page.wait_for_function(READY_JS, timeout=30000)
                check("offline reload renders the game", True)
            except Exception as err:
                diag = ""
                try:
                    diag = str(page.evaluate(
                        """() => ({
                          heading: (document.querySelector("h1") || {}).textContent || "",
                          controls: !!(window.__controlsTest && window.__controlsTest.getYaw),
                          canvas: (document.querySelector(".rift-stage canvas") || {}).width || 0,
                          controller: !!navigator.serviceWorker.controller
                        })"""
                    ))
                except Exception as inner:
                    diag = str(inner)
                check("offline reload renders the game", False, "%s %s" % (err, diag))

            # Snapshot before the intentional 416, which is a client error status.
            failed = list(box["failed"])
            bad = list(box["bad"])
            console = list(box["console"])
            page_errors = list(box["page"])
            check(
                "offline reload has 0 failed requests",
                not failed and not bad,
                "failed:\n" + "\n".join(failed[:40]) + "\nbad:\n" + "\n".join(bad[:40]),
            )
            check("offline reload has 0 console errors", not console, "\n".join(console[:20]))
            check("offline reload has 0 page errors", not page_errors, "\n".join(page_errors[:20]))

            worker_nav = False
            try:
                worker_nav = bool(page.evaluate(
                    """() => {
                      const nav = performance.getEntriesByType("navigation")[0];
                      return !!(navigator.serviceWorker.controller && nav && nav.workerStart > 0);
                    }"""
                ))
            except Exception as err:
                worker_nav = False
                print(err, flush=True)
            from_sw = False
            if response is not None:
                marker = getattr(response, "from_service_worker", False)
                from_sw = bool(marker() if callable(marker) else marker)
            check(
                "document served from the service worker",
                from_sw and worker_nav,
                "from_service_worker=%s worker_nav=%s" % (from_sw, worker_nav),
            )

            js_url = "/riftwake/" + js_rel
            try:
                got = page.evaluate(RANGE_JS, js_url)
            except Exception as err:
                check("offline range reads " + js_rel, False, str(err))
                got = None
            if got:
                partial = got["partial"]
                full = got["full"]
                bad_range = got["bad"]
                ctype = (partial.get("ct") or "").split(";")[0].strip().lower()
                check(
                    js_rel + " bytes=0-1023 is 206",
                    partial["status"] == 206
                    and partial["cr"] == "bytes 0-1023/%d" % js_size
                    and partial["len"] == 1024
                    and partial["head"] == js_head
                    and str(partial.get("ar") or "").lower() == "bytes"
                    and ctype in ("text/javascript", "application/javascript"),
                    str({k: partial[k] for k in ("status", "cr", "len", "ar", "ct", "cl")}),
                )
                check(
                    js_rel + " bytes=999999999- is 416",
                    bad_range["status"] == 416 and bad_range["cr"] == "bytes */%d" % js_size,
                    str(bad_range),
                )
                check(
                    js_rel + " full GET is 200",
                    full["status"] == 200 and full["len"] == js_size and full["head"] == js_head,
                    str({k: full[k] for k in ("status", "len", "ct", "cl")}),
                )
    finally:
        with contextlib.suppress(Exception):
            if context is not None:
                context.close()
        with contextlib.suppress(Exception):
            if browser is not None:
                browser.close()
        stop_server(httpd, thread)
        for path in cleanup:
            shutil.rmtree(path, ignore_errors=True)

    print(
        "summary: passed=%d failed=%d precache=%d/%d"
        % (passed, len(fails), counts["precache_present"], counts["precache_total"]),
        flush=True,
    )
    if fails:
        print("FAIL %d check(s)" % len(fails), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as err:
        print("FAIL " + str(err), flush=True)
        raise SystemExit(1)
