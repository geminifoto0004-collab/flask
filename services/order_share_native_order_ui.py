"""Use ORDER's native guest templates on Render while preserving all fast caches."""
from __future__ import annotations

from services.order_share_image_policy import source_match
from services.order_cdn_grant import enabled as _cdn_v2_enabled

import copy
import hashlib
import importlib.util
import re
import threading
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote

from flask import Response, current_app, g, has_request_context, request

from blueprints.b2_test_bp import b2_test_bp
from services import order_public_share_fast as _fast
from services import order_public_share_multi_b2_page as _page
from services import order_share_direct_cover_cache as _direct
from services import order_share_render_cache as _render
from order_tracking.share_common import apply_shipping_summary, derive_shipping_summary
from services.order_share_image_policy import bool_default

ROOT = Path(__file__).resolve().parents[1]
ORDER = ROOT / "order_tracking"
TPL = ORDER / "templates" / "tracking"
STATIC = ORDER / "static"
_BROWSER_CACHE_SCRIPT = STATIC / "tracking" / "js" / "order_guest_image_cache.js"
_LOCK = threading.RLock()
_COMPILED = {}
_ORIG_RENDER = _render._ORIGINAL_RENDER_TEMPLATE

_STATIC_RE = re.compile(r"\{\{\s*url_for\(\s*['\"]tracking_bp\.static['\"]\s*,\s*filename\s*=\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
_GUEST_RE = re.compile(r"\{\{\s*url_for\(\s*['\"]tracking_bp\.local_guest_customer['\"]\s*,\s*token\s*=\s*token\s*\)\s*\}\}")


def _load_status_module():
    path = ORDER / "status_definitions.py"
    spec = importlib.util.spec_from_file_location("_order_native_status", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _status_module():
    return _load_status_module()


def _key(value):
    return str(value or "").strip().upper()


def _label(value, lang):
    key = _key(value)
    try:
        item = (_status_module().STATUS_LABELS or {}).get(key) or {}
        text = str(item.get(lang) or "").strip()
        if text:
            return text
    except Exception:
        pass
    return "进行中" if lang == "zh_cn" else "En proceso"


def _stage(value):
    key = _key(value)
    try:
        groups = _status_module().STAGE_GROUPS or {}
        for name in ("draft", "sampling", "production", "shipping"):
            if key in ((groups.get(name) or {}).get("status_keys") or []):
                return name
        if key in ((groups.get("completed") or {}).get("status_keys") or []):
            return "shipping"
    except Exception:
        pass
    return "order"


def _is_image(asset):
    return isinstance(asset, dict) and (
        _key(asset.get("asset_type")) == "IMAGE"
        or str(asset.get("content_type") or "").lower().startswith("image/")
    )


def _route(token, asset):
    key = str((asset or {}).get("asset_key") or "").strip().lower()
    return f"/share/{token}/image/{key}" if len(key) == 64 else ""


def _preview_sha(asset):
    field = 'thumb_sha256' if asset.get('thumb_object_key') else 'sha256'
    value = str(asset.get(field) or '').strip().lower()
    return value if re.fullmatch(r'[0-9a-f]{64}', value) else ''


def _images(order, workflow, token):
    assets = []
    for raw in order.get('assets') or []:
        if not _is_image(raw):
            continue
        source = source_match(raw, order)
        if source is False:
            continue
        asset = dict(raw)
        if source:
            asset['source_uploaded_at'] = source.get('uploaded_at')
            asset['source_uploaded_at_epoch'] = source.get('uploaded_at_epoch')
        assets.append(asset)
    wf_keys = {
        str((workflow or {}).get("workflow_key") or "").strip(),
        str((workflow or {}).get("workflow_number") or "").strip(),
    } - {""}
    if workflow:
        groups = [
            ("workflow", [a for a in assets if str(a.get("workflow_key") or "").strip() in wf_keys]),
            ("order", [a for a in assets if not str(a.get("workflow_key") or "").strip()]),
        ]
    else:
        groups = [("order", assets)]
    result = []
    documents = order.get('documents') or []
    document_shas = set(order.get('pdf_page_hashes') or []) | {str(p.get('sha256') or '') for d in documents for p in d.get('pages') or []}
    for kind, rows in groups:
        for asset in rows:
            if str(asset.get('sha256') or '') in document_shas:
                continue
            url = _route(token, asset)
            if url:
                result.append({
                    'name': str(asset.get('display_name') or 'Imagen'),
                    'media_type': 'image', 'pdf_page_number': 0, 'pdf_page_count': 0,
                    'url': url, 'preview_url': url, '_source_kind': kind,
                    'preview_sha256': _preview_sha(asset),
                    'uploaded_at': str(asset.get('source_uploaded_at') or ''),
                    'uploaded_at_epoch': int(asset.get('source_uploaded_at_epoch') or 0),
                })
        by_sha = {str(a.get('sha256') or ''): a for a in rows}
        for doc in sorted(documents, key=lambda d: (str(d.get('uploaded_at') or ''), str(d.get('id') or '')), reverse=True):
            doc_workflow = str(doc.get('workflow_key') or '')
            if (kind == 'workflow') != bool(doc_workflow):
                continue
            if doc_workflow and doc_workflow not in wf_keys:
                continue
            for page in sorted(doc.get('pages') or [], key=lambda p: int(p.get('page') or 0)):
                asset = by_sha.get(str(page.get('sha256') or ''))
                if not asset:
                    continue
                url = _route(token, asset)
                result.append({
                    'name': str(doc.get('filename') or 'PDF'), 'document_name': str(doc.get('filename') or 'PDF'),
                    'document_id': str(doc.get('id') or doc.get('content_hash') or ''),
                    'uploaded_at': str(doc.get('uploaded_at') or ''),
                    'uploaded_at_epoch': int((source_match(asset, order) or {}).get('uploaded_at_epoch') or 0),
                    'media_type': 'pdf_page', 'pdf_page_number': int(page.get('page') or 0),
                    'pdf_page_count': int(doc.get('page_count') or 0),
                    'url': url, 'preview_url': url.replace('/image/', '/thumb/', 1), '_source_kind': kind,
                    'preview_sha256': _preview_sha(asset),
                })

    return result


def _pick(workflow, order, key):
    value = (workflow or {}).get(key)
    return value if value not in (None, "") else order.get(key)


def _logistics_filter_key(rows):
    has_transit = False
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        status = _key(item.get("status"))
        pickup = str(item.get("pickup_status") or "").strip().lower()
        if status == "ARRIVED_IQUIQUE" and pickup != "picked_up":
            return "pending_pickup"
        if status == "IN_TRANSIT":
            has_transit = True
    return "in_transit" if has_transit else "none"


def _fully_retired(order):
    """A pickup in one container never completes the whole ORDER."""
    workflows = (order or {}).get("workflows") or []
    rows = (order or {}).get("logistics") or []
    if not workflows or not rows or (order or {}).get("extra_pickup_only"):
        return False
    for workflow in workflows:
        if not isinstance(workflow, dict) or _key(workflow.get("status") or workflow.get("current_status")) != "COMPLETED":
            return False
        shipping = derive_shipping_summary(workflow.get("timeline") or [])
        if _key(shipping.get("last_shipping_status") or workflow.get("last_shipping_status")) == "PARTIAL_SHIPPED":
            return False
    return all(
        isinstance(row, dict)
        and str(row.get("container_no") or "").strip()
        and _key(row.get("status")) == "ARRIVED_IQUIQUE"
        and str(row.get("pickup_status") or "").strip().lower() == "picked_up"
        for row in rows
    )


def _logistics_filter_keys(rows):
    keys = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        status = _key(row.get("status"))
        pickup = str(row.get("pickup_status") or "").strip().lower()
        if status == "IN_TRANSIT":
            keys.add("in_transit")
        elif status == "ARRIVED_IQUIQUE" and pickup != "picked_up":
            keys.add("pending_pickup")
    return sorted(keys)


def _card(order, workflow, token, retired=None):
    wf_no = str((workflow or {}).get("workflow_number") or (workflow or {}).get("workflow_key") or "").strip()
    order_no = str(order.get("order_number") or "").strip()
    pickup_only = bool(order.get("extra_pickup_only"))
    status = "COMPLETED" if pickup_only else ((workflow or {}).get("status") or order.get("order_status") or "")
    detail_key = wf_no or order_no
    shipping = workflow or order
    logistics_rows = [dict(x) for x in (order.get("logistics") or []) if isinstance(x, dict)]
    retired = _fully_retired(order) if retired is None else retired
    card = {
        "workflow_number": wf_no, "order_number": order_no, "current_status": status,
        "status_zh": _label(status, "zh_cn"), "status_es": _label(status, "es"),
        "display_status_key": "RETIRED" if retired else status,
        "is_retired": retired,
        "partial_pickup": not retired and any(
            str(row.get("pickup_status") or "").strip().lower() == "picked_up"
            for row in logistics_rows
        ),
        "product_name": _pick(workflow, order, "product_name"),
        "production_type": _pick(workflow, order, "production_type"),
        "product_code": _pick(workflow, order, "product_code"),
        "quantity": _pick(workflow, order, "quantity"),
        "order_date": order.get("order_date"),
        "expected_delivery_date": _pick(workflow, order, "expected_delivery_date"),
        "last_shipping_date": shipping.get("last_shipping_date") or "",
        "last_shipping_status": shipping.get("last_shipping_status") or "",
        "partial_ship_count": shipping.get("partial_ship_count") or 0,
        "shipping_zh": shipping.get("shipping_zh") or "",
        "shipping_es": shipping.get("shipping_es") or "",
        "logistics": logistics_rows,
        "logistics_filter": _logistics_filter_key(logistics_rows),
        "logistics_filter_keys": _logistics_filter_keys(logistics_rows),
        "extra_pickup_only": pickup_only,
        "images": _images(order, workflow, token),
        "detail_url": f"/share/{token}/order/{quote(detail_key, safe='')}",
    }
    card['documents'] = [dict(d, available_pages=sum(1 for image in card['images']
                          if image.get('document_id') == d.get('id')))
                         for d in order.get('documents') or []
                         if not d.get('workflow_key') or str(d.get('workflow_key')) in {wf_no, str((workflow or {}).get('workflow_key') or '')}]
    if workflow:
        apply_shipping_summary(card, derive_shipping_summary(workflow.get("timeline") or []))
    if retired:
        card.update(status_zh="已取完", status_es="Retirado")
    return card


def _cards(space, token):
    result = {}
    for order in (space or {}).get("orders") or []:
        if not isinstance(order, dict):
            continue
        order_status = _key(order.get("order_status") or order.get("status"))
        if order_status and order_status != "ACTIVE":
            continue
        workflows = [w for w in (order.get("workflows") or []) if isinstance(w, dict)]
        retired = _fully_retired(order)
        for workflow in workflows or [None]:
            card = _card(order, workflow, token, retired)
            number = card["workflow_number"] or card["order_number"]
            if not number:
                continue
            key = ("workflow" if card["workflow_number"] else "order", number)
            previous = result.get(key)
            if previous is None or (previous["extra_pickup_only"] and not card["extra_pickup_only"]):
                result[key] = card
    normal_orders = {card["order_number"] for card in result.values() if not card["extra_pickup_only"]}
    return [card for card in result.values() if not card["extra_pickup_only"] or card["order_number"] not in normal_orders]


def _expiry(share):
    value = (share or {}).get("expires_at")
    if not value:
        return 0
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except Exception:
            return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _browser_cache_script():
    """Optional acceleration must never prevent an authorized guest page rendering."""
    if not _cdn_v2_enabled():
        return ""
    try:
        return _BROWSER_CACHE_SCRIPT.read_text("utf-8")
    except (OSError, UnicodeError):
        return ""


@lru_cache(maxsize=1)
def _fingerprint():
    h = hashlib.sha256()
    h.update(b"cdn-v2-on" if _cdn_v2_enabled() else b"cdn-v2-off")
    for path in (
        Path(__file__), TPL / "guest_customer.html", TPL / "guest_order.html",
        TPL / "_guest_share_common.html", ROOT / "templates" / "tracking" / "_guest_share_common.html",
        ROOT / "services" / "order_public_share_fast.py",
        ORDER / "status_definitions.py", STATIC / "css" / "guest.css",
        STATIC / "js" / "ui_i18n.js", STATIC / "js" / "theme.js",
        STATIC / "js" / "guest_reports.js", _BROWSER_CACHE_SCRIPT,
        STATIC / "js" / "media_new.js", STATIC / "css" / "media_new.css",
        STATIC / "js" / "pdf_documents.js", STATIC / "css" / "pdf_documents.css",
        STATIC / "js" / "guest_detail.js", STATIC / "css" / "guest_detail.css",
        TPL / "_guest_pdf_documents.html",
        STATIC / "css" / "share_queue_ui_patch.css",
        STATIC / "js" / "share_queue_ui_patch.js",
    ):
        if path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()


def _customer_context(space, share, token):
    customer = (space or {}).get("customer") or {}
    expires = _expiry(share)
    cards = _cards(space, token)
    logistics_counts = {
        key: sum(bool(card["logistics_filter_keys"]) if key == "all" else key in card["logistics_filter_keys"] for card in cards)
        for key in ("all", "in_transit", "pending_pickup")
    }
    status_counts = dict.fromkeys(("all", "unconfirmed", "confirmed", "done", "retired"), 0)
    for card in cards:
        if card["extra_pickup_only"]:
            continue
        status = str(card.get("display_status_key") or card.get("current_status") or "").upper()
        group = ("retired" if status == "RETIRED" else "unconfirmed" if status in
                 {"QUOTE_CONFIRMING", "DRAFT_CONFIRMING", "SAMPLE_CONFIRMING"} else
                 "done" if status in {"COMPLETED", "ALL_SHIPPED", "SHIPPED"} else "confirmed")
        status_counts[group] += 1
        status_counts["all"] += 1
    return {
        "customer_name": str(customer.get("customer_name") or customer.get("customer_key") or ""),
        "token": token, "orders": cards,
        "normal_card_count": sum(not card["extra_pickup_only"] for card in cards),
        "extra_pickup_count": sum(card["extra_pickup_only"] for card in cards),
        "has_logistics_filter": any(str(card.get("logistics_filter") or "none") != "none" for card in cards),
        "logistics_counts": logistics_counts,
        "status_counts": status_counts,
        "expires_at_epoch": expires,
        "is_permanent": not bool(expires), "allow_pdf_download": False, "pdf_count": 0,
        "show_pdf_pages": bool((share or {}).get("show_pdf_pages", True)),
        "allow_report_pdf_download": bool((share or {}).get("allow_report_pdf_download", False)),
        "show_images": bool((share or {}).get("show_images", True)),
        "show_workflow_images": bool_default((share or {}).get("show_workflow_images")),
        "STATIC_VER": _fingerprint()[:12],
        "status_filter_mode": str((share or {}).get("status_filter_mode") or "simple"),
        "cloud_guest_base_url": f"/share/{token}",
        "order_image_cache_enabled": bool(_browser_cache_script()),
        "order_cache_scope": str((share or {}).get("token_hash") or ""),
    }


def _history(workflow):
    return [{
        "date": item.get("action_date") or "", "status_key": _key(item.get("status") or item.get("to_status")),
        "status_es": _label(item.get("status") or item.get("to_status"), "es"),
        "status_zh": _label(item.get("status") or item.get("to_status"), "zh_cn"),
    } for item in ((workflow or {}).get("timeline") or []) if isinstance(item, dict)]


def _stages(card, workflow):
    defs = [("order", "Pedido"), ("draft", "Diseño"), ("sampling", "Muestra"), ("production", "Producción"), ("shipping", "Envío")]
    dates = {"order": card.get("order_date")} if card.get("order_date") else {}
    for item in ((workflow or {}).get("timeline") or []):
        if isinstance(item, dict) and item.get("action_date"):
            dates.setdefault(_stage(item.get("status") or item.get("to_status")), item.get("action_date"))
    keys = [x[0] for x in defs]
    current = _stage(card.get("current_status"))
    idx = keys.index(current) if current in keys else 0
    return [{"key": key, "label_es": es, "date": dates.get(key) or "", "state": "done" if i < idx else "current" if i == idx else "pending"} for i, (key, es) in enumerate(defs)]


def _order_context(space, share, token, detail_key):
    for order in (space or {}).get("orders") or []:
        if not isinstance(order, dict):
            continue
        workflows = [w for w in (order.get("workflows") or []) if isinstance(w, dict)]
        for workflow in workflows:
            if detail_key in {str(workflow.get("workflow_number") or "").strip(), str(workflow.get("workflow_key") or "").strip()}:
                card = _card(order, workflow, token)
                expires = _expiry(share)
                customer = (space or {}).get("customer") or {}
                return {"customer_name": str(customer.get("customer_name") or ""), "order": card, "history": _history(workflow), "timeline_stages": _stages(card, workflow), "token": token, "expires_at_epoch": expires, "is_permanent": not bool(expires), "STATIC_VER": _fingerprint()[:12], "cloud_guest_base_url": f"/share/{token}"}
        if not workflows and detail_key == str(order.get("order_number") or "").strip():
            card = _card(order, None, token)
            expires = _expiry(share)
            customer = (space or {}).get("customer") or {}
            return {"customer_name": str(customer.get("customer_name") or ""), "order": card, "history": [], "timeline_stages": _stages(card, None), "token": token, "expires_at_epoch": expires, "is_permanent": not bool(expires), "STATIC_VER": _fingerprint()[:12], "cloud_guest_base_url": f"/share/{token}"}
    return None


def _source(name):
    text = (TPL / name).read_text("utf-8")
    text = _STATIC_RE.sub(lambda m: "/tracking/static/tracking/" + m.group(1), text)
    return _GUEST_RE.sub("{{ cloud_guest_base_url }}", text)


def _template(app, name):
    key = (id(app), name, _fingerprint())
    with _LOCK:
        if key in _COMPILED:
            return _COMPILED[key]
    with app.app_context():
        tpl = app.jinja_env.from_string(_source(name))
    with _LOCK:
        # The wall and order detail are different templates. Keep both compiled
        # for this app/fingerprint rather than evicting the wall on every detail.
        stale = [old for old in _COMPILED if old[0] == key[0] and old[2] != key[2]]
        for old in stale:
            _COMPILED.pop(old, None)
        return _COMPILED.setdefault(key, tpl)


def _render_native(app, name, context):
    with app.app_context():
        return _template(app, name).render(**context)


def _native_skeleton(app, share, bundle):
    space = copy.deepcopy((bundle or {}).get("space") or {})
    if not space:
        return None
    # Snapshot and HTML cache rebuilds run in background workers, without an
    # incoming HTTP request. Guest templates still resolve url_for('static', ...).
    # Supply the same request environment as a real /share page so a successful
    # snapshot refresh can replace the persisted HTML (instead of retaining
    # a pre-upload wall that says "Sin imagen").
    with app.test_request_context(f"/share/{_render._TOKEN_PLACEHOLDER}", method="GET"):
        return _render_native(
            app, "guest_customer.html",
            _customer_context(space, share, _render._TOKEN_PLACEHOLDER),
        )


def _native_fallback(template_name, *args, **kwargs):
    if template_name != _render._TEMPLATE:
        return _ORIG_RENDER(template_name, *args, **kwargs)
    return _render_native(current_app._get_current_object(), "guest_customer.html", _customer_context(kwargs.get("space") or {}, kwargs.get("share") or {}, str(kwargs.get("share_token") or "")))


def _cover_assets(space, limit=6):
    result = []
    for order in (space or {}).get("orders") or []:
        assets = [a for a in (order.get("assets") or []) if _is_image(a) and a.get("object_key")]
        workflows = [w for w in (order.get("workflows") or []) if isinstance(w, dict)]
        if not workflows and assets:
            result.append(assets[0])
        for workflow in workflows:
            keys = {str(workflow.get("workflow_key") or "").strip(), str(workflow.get("workflow_number") or "").strip()} - {""}
            chosen = next((a for a in assets if str(a.get("workflow_key") or "").strip() in keys), None) or next((a for a in assets if not str(a.get("workflow_key") or "").strip()), None)
            if chosen:
                result.append(chosen)
            if len(result) >= limit:
                return result
    return result[:limit]


def _inject(html, token, space):
    if not html or not token:
        return html
    started = time.perf_counter(); count = hits = misses = 0; sign_ms = 0.0; urls = []
    try:
        for asset in _cover_assets(space, getattr(_render, "_DIRECT_COVER_LIMIT", 6)):
            key = str(asset.get("asset_key") or "").strip().lower()
            marker = attr = None
            for one_attr in ("src", "data-src"):
                marker = next((m for m in _direct._route_markers(token, key, one_attr) if m in html), None)
                if marker:
                    attr = one_attr; break
            if not marker:
                continue
            try:
                url, _, hit, one_ms = _direct._cached_signed_get(asset)
            except Exception:
                continue
            from html import escape
            html = html.replace(marker, f'{attr}="{escape(str(url), quote=True)}"', 1)
            urls.append(url); count += 1; sign_ms += float(one_ms or 0); hits += int(hit); misses += int(not hit)
        if _cdn_v2_enabled():
            # Managed cache hits need no network; avoid unconditional image preload.
            return _direct._inject_resource_hints(html, urls, preload=False)
        return _direct._inject_resource_hints(html, urls)
    finally:
        if has_request_context():
            g._order_direct_cover_count = count; g._order_direct_cover_sign_ms = sign_ms
            g._order_direct_cover_cache_hits = hits; g._order_direct_cover_cache_misses = misses
            g._order_direct_cover_inject_ms = (time.perf_counter() - started) * 1000.0


@b2_test_bp.before_app_request
def _native_detail():
    if request.method != "GET":
        return None
    parts = (request.path or "").strip("/").split("/")
    if len(parts) != 4 or parts[0] != "share" or parts[2] != "order":
        return None
    token = parts[1]
    share, bundle, error = _page._load_page_data(token)
    if error:
        return error
    space = bundle.get("space") or {}; _fast._filter_space(space, share)
    context = _order_context(space, share, token, unquote(parts[3]))
    if not context:
        return Response("Pedido no encontrado.", 404, mimetype="text/plain")
    response = Response(_render_native(current_app._get_current_object(), "guest_order.html", context), mimetype="text/html")
    response.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
    response.headers["X-Order-UI-Source"] = "order_tracking-native"
    return response


@b2_test_bp.after_app_request
def _ui_header(response):
    parts = (request.path or "").strip("/").split("/")
    if parts and parts[0] == "share" and (len(parts) == 2 or (len(parts) == 4 and parts[2] == "order")):
        response.headers["X-Order-UI-Source"] = "order_tracking-native"
    return response


def install():
    _render._compute_template_hash = lambda app: _fingerprint()
    _render._render_skeleton = _native_skeleton
    _render._ORIGINAL_RENDER_TEMPLATE = _native_fallback
    _render._cover_assets = _cover_assets
    _render._inject_direct_cover_urls = _inject


install()
