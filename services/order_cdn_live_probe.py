"""Explicitly configured, bounded read-only probe; never logs capabilities."""
import hashlib
import os
import re
import threading
import time
from urllib.parse import urlsplit
from html.parser import HTMLParser

class _PreviewParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
    def handle_starttag(self, tag, attrs):
        if tag != "img":
            return
        a = dict(attrs)
        path = a.get("data-order-preview-route", "")
        sha = a.get("data-order-preview-sha", "")
        if re.fullmatch(r"/share/[A-Za-z0-9_-]+/thumb/[a-f0-9]{64}", path) and re.fullmatch(r"[a-f0-9]{64}", sha):
            self.rows.append((path, sha))

def _probe(app, token):
    import requests
    import json
    try:
        # Exercise actual installed route chain, not a separate mock signer.
        with app.test_client() as client:
            page = client.get("/share/" + token, base_url="https://flask-393d.onrender.com")
            parser = _PreviewParser()
            if page.status_code == 200:
                parser.feed(page.get_data(as_text=True))
            print("[ORDER-CDN-PROBE] " + json.dumps(dict(page=page.status_code, eligible=len(parser.rows))), flush=True)
            seen = set()
            for path, sha in parser.rows:
                if path in seen:
                    continue
                seen.add(path)
                if len(seen) > 2:
                    break
                for bypass in (False, True, False):
                    r = client.get(path + ("?cdn_bypass=1" if bypass else ""), base_url="https://flask-393d.onrender.com", follow_redirects=False)
                    url = r.headers.get("Location", "")
                    host = urlsplit(url).hostname or ""
                    out = dict(sample=len(seen), bypass=bypass, redirect=r.status_code,
                               target="worker" if "/order-v2/" in url else "b2",
                               backend=r.headers.get("X-Order-Storage-Backend", "unknown"))
                    if r.status_code == 302 and urlsplit(url).scheme == "https" and (host.endswith(".workers.dev") or host.endswith(".backblazeb2.com")):
                        try:
                            start = time.monotonic()
                            with requests.get(url, headers={"Origin":"https://flask-393d.onrender.com"}, timeout=(5,12), allow_redirects=False, stream=True) as resp:
                                out.update(status=resp.status_code, ms=round((time.monotonic()-start)*1000),
                                           cors=resp.headers.get("Access-Control-Allow-Origin", ""),
                                           version=resp.headers.get("X-Order-CDN-Version", ""),
                                           cache=resp.headers.get("X-Order-CDN-Cache", ""),
                                           revision=resp.headers.get("X-Order-CDN-Revision", ""),
                                           failure_stage=resp.headers.get("X-Order-CDN-Error", ""),
                                           upstream_status=resp.headers.get("X-Order-CDN-Origin-Status", ""),
                                           edge=(resp.headers.get("CF-Ray", "").rsplit("-",1)[-1]),
                                           mime=resp.headers.get("Content-Type", "").split(";")[0],
                                           etag_matches=resp.headers.get("ETag") == '"sha256-' + sha + '"')
                                if resp.status_code == 200:
                                    h = hashlib.sha256(); n = 0
                                    for chunk in resp.iter_content(65536):
                                        n += len(chunk)
                                        if n > 16*1024*1024:
                                            break
                                        h.update(chunk)
                                    out.update(bytes=n, digest_matches=n<=16*1024*1024 and h.hexdigest()==sha)
                        except Exception as exc:
                            out["error"] = type(exc).__name__
                    print("[ORDER-CDN-PROBE] " + json.dumps(out), flush=True)
        print("[ORDER-CDN-PROBE] finished", flush=True)
    except Exception as exc:
        print("[ORDER-CDN-PROBE] failed " + type(exc).__name__, flush=True)

def schedule(app):
    token = str(os.environ.get("ORDER_CDN_PROBE_SHARE") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,180}", token):
        return
    # Run after Flask setup; limited to two images, six GETs, no writes.
    def run():
        time.sleep(5)
        _probe(app, token)
    threading.Thread(target=run, daemon=True, name="order-cdn-live-probe").start()
