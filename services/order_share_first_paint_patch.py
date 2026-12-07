"""Compress and inline public-share assets without bypassing the snapshot loader."""
from __future__ import annotations

import gzip
import hashlib
import re

from flask import request

from blueprints.b2_test_bp import b2_test_bp
from services import order_share_native_order_ui as _native
from services import order_share_render_cache as _render

_ORIGINAL_SOURCE = _native._source
_PREVIOUS_TEMPLATE_HASH = _render._compute_template_hash
_VERSION = "first-paint-optional-browser-cache-20261206"
_STYLE_MARKER = "ORDER_FIRST_PAINT_V1"


def _inline_guest_assets(text):
    """Ship the small guest UI with HTML instead of six serial static requests.

    Keep each script at its existing execution position. Language initialization
    still follows the saved-language seed, and report handlers still see the body.
    The queue enhancement is included after reports, as the old theme loader did.
    """
    static = _native.STATIC

    def raw_file(relative):
        return "{% raw %}" + (static / relative).read_text("utf-8") + "{% endraw %}"

    text = re.sub(
        r'<link\s+rel="stylesheet"\s+href="/tracking/static/tracking/css/guest\.css[^\"]*"\s*>',
        lambda _: '<style data-order-inline-asset="guest.css">' + raw_file("css/guest.css") + '</style>',
        text,
        count=1,
    )
    for filename in ("ui_i18n.js", "theme.js", "guest_reports.js", "media_new.js"):
        text = re.sub(
            r'<script\b[^>]*\bsrc="/tracking/static/tracking/js/' + re.escape(filename) + r'[^\"]*"[^>]*>\s*</script>',
            lambda _, filename=filename: '<script data-order-inline-asset="' + filename + '">' + raw_file("js/" + filename) + '</script>',
            text,
            count=1,
        )

    text = re.sub(r'<link\s+rel="stylesheet"\s+href="/tracking/static/tracking/css/media_new\.css[^\"]*"\s*>',
                  lambda _: '<style>' + raw_file('css/media_new.css') + '</style>', text, count=1)

    # theme.js discovers its dynamic queue assets from document.currentScript.src.
    # Its inline form has no src; provide both assets explicitly instead.
    queue_css = '<style data-share-queue-ui-patch="css">' + raw_file("css/share_queue_ui_patch.css") + '</style>'
    queue_js = '<script data-share-queue-ui-patch="js">' + raw_file("js/share_queue_ui_patch.js") + '</script>'
    text = text.replace('</head>', queue_css + '</head>', 1)
    return text.replace('</body>', queue_js + '</body>', 1)


def _source_first_paint(name):
    text = _ORIGINAL_SOURCE(name)
    if name != "guest_customer.html" or _STYLE_MARKER in text:
        return text

    text = _inline_guest_assets(text)
    script = _native._browser_cache_script()
    if script:
        text = text.replace('{# ORDER_BROWSER_CACHE_SCRIPT #}',
            '{% if order_image_cache_enabled|default(false) %}<script>{% raw %}'
            + script + '{% endraw %}</script>{% endif %}', 1)

    # Only the first row needs eager images.  The next cards are below/near the fold
    # and should not compete with the first visible thumbnails on a fresh connection.
    text = text.replace("loop.first and card_loop.index <= 4", "loop.first and card_loop.index <= 2")
    style = (
        f"<style>/* {_STYLE_MARKER} */"
        "@supports (content-visibility:auto){"
        "@media (min-width:700px){"
        ".guest-card:nth-child(n+7){content-visibility:auto;contain-intrinsic-size:auto 520px}"
        "}"
        "}"
        "</style>"
    )
    return text.replace("</head>", style + "</head>", 1)


def _template_hash_first_paint(app):
    base = str(_PREVIOUS_TEMPLATE_HASH(app) or "")
    return hashlib.sha256((base + "|" + _VERSION).encode("utf-8")).hexdigest()


_native._source = _source_first_paint
_render._compute_template_hash = _template_hash_first_paint
try:
    _native._fingerprint.cache_clear()
except Exception:
    pass
try:
    with _native._LOCK:
        _native._COMPILED.clear()
except Exception:
    pass


@b2_test_bp.after_app_request
def _gzip_order_share_html(response):
    try:
        if request.method != "GET":
            return response
        parts = str(request.path or "").strip("/").split("/")
        if len(parts) != 2 or parts[0] != "share":
            return response
        if response.status_code != 200 or response.direct_passthrough:
            return response
        if response.headers.get("Content-Encoding"):
            return response
        if "gzip" not in str(request.headers.get("Accept-Encoding") or "").lower():
            return response
        if not str(response.mimetype or "").lower().startswith("text/html"):
            return response

        raw = response.get_data()
        if len(raw) < 4096:
            return response
        compressed = gzip.compress(raw, compresslevel=4)
        if len(compressed) + 128 >= len(raw):
            return response

        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        vary = [x.strip() for x in str(response.headers.get("Vary") or "").split(",") if x.strip()]
        if not any(x.lower() == "accept-encoding" for x in vary):
            vary.append("Accept-Encoding")
        response.headers["Vary"] = ", ".join(vary)
        response.headers["X-Order-HTML-Raw-Bytes"] = str(len(raw))
        response.headers["X-Order-HTML-Gzip-Bytes"] = str(len(compressed))
    except Exception as exc:
        print(f"[WARN] ORDER share gzip skipped: {type(exc).__name__}: {exc}")
    return response


print("[ORDER] first-paint assets ready: gzip + inline guest assets + 2 eager covers")


@b2_test_bp.record_once
def _start_optional_cdn_probe(state):
    from services.order_cdn_live_probe import schedule
    schedule(state.app)
    from services.order_share_signing_keyring import schedule_migration_probe
    schedule_migration_probe(state.app)
