"""Fast/scoped ORDER public-share layer.

This module is imported before b2_test_bp is registered. It intercepts the ORDER
public-share endpoints and keeps hot public reads away from repeated schema checks
and repeated TiDB token/asset lookups.
"""
import copy
import re
from datetime import datetime
from io import BytesIO
import hashlib
from services.order_share_links import share_token_hash
import threading
import time

from flask import Response, jsonify, redirect, render_template, request
from PIL import Image, ImageOps

from blueprints.b2_test_bp import (
    b2_test_bp,
    _ensure_order_cloud_tables,
    _order_cloud_auth_source,
)
from database import check_column_exists, get_cursor, get_db_connection, get_row_dict
from services.order_share_image_policy import asset_allowed, bool_default, filter_assets_in_space

_SCOPE_RANK = {'current': 0, '6m': 1, '12m': 2, 'all': 3}

# Public-share hot-path cache.  Share/order data changes comparatively rarely but a
# customer page can request hundreds of images in a short burst.  Keep token and
# customer-space lookups in-process briefly so those requests do not each cross the
# Render <-> TiDB network.
_SHARE_CACHE_TTL = 10.0  # V140: cross-worker visibility edits converge within 10s
_SPACE_CACHE_TTL = 30.0
_ASSET_CACHE_TTL = 10.0
_cache_lock = threading.RLock()
_share_cache = {}
_space_cache = {}
_asset_cache = {}
_share_columns_ready = False
_share_columns_lock = threading.Lock()


def invalidate_asset_cache(asset_keys):
    keys = [str(x or '').strip().lower() for x in (asset_keys or []) if str(x or '').strip()]
    if not keys:
        return
    with _cache_lock:
        for key in keys:
            _asset_cache.pop(key, None)


def _cache_get(cache, key):
    now = time.monotonic()
    with _cache_lock:
        item = cache.get(key)
        if not item:
            return None
        expires_at, value = item
        if expires_at <= now:
            cache.pop(key, None)
            return None
        return value


def _cache_put(cache, key, value, ttl):
    with _cache_lock:
        cache[key] = (time.monotonic() + float(ttl), value)
    return value


def invalidate_customer_space_cache(customer_key):
    """Drop one customer's hot Render space after ORDER publishes fresh TiDB data."""
    customer_key = str(customer_key or "").strip()
    if not customer_key:
        return
    with _cache_lock:
        _space_cache.pop(customer_key, None)


def _scope(value):
    value = str(value or 'current').strip().lower()
    aliases = {'default':'current','same':'current','3m':'current','6':'6m','6months':'6m','halfyear':'6m','12':'12m','1y':'12m','year':'12m','history':'all','all_history':'all'}
    value = aliases.get(value, value)
    return value if value in _SCOPE_RANK else 'current'


def _status_filter_mode(value):
    return 'full' if str(value or '').strip().lower() in {'full', 'all', 'exact', 'detailed'} else 'simple'


def _ensure_share_columns():
    """Run the idempotent migration once per Render process, never per request."""
    global _share_columns_ready
    if _share_columns_ready:
        return
    with _share_columns_lock:
        if _share_columns_ready:
            return
        # The first customer GET may arrive before the desktop makes a sync
        # POST. Ensure the additive cloud_assets.customer_visible column
        # exists before all public thumbnail/snapshot queries rely on it.
        from services.order_cloud_asset_service import init_order_cloud_asset_table
        init_order_cloud_asset_table()
        conn = get_db_connection(); cur = get_cursor(conn)
        try:
            if not check_column_exists(cur, 'cloud_share_tokens', 'history_scope'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN history_scope VARCHAR(16) NULL")
            if not check_column_exists(cur, 'cloud_share_tokens', 'status_filter_mode'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN status_filter_mode VARCHAR(16) NOT NULL DEFAULT 'simple'")
            if not check_column_exists(cur, 'cloud_share_tokens', 'include_cancelled'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN include_cancelled BOOLEAN NOT NULL DEFAULT FALSE")
            if not check_column_exists(cur, 'cloud_share_tokens', 'show_pdf_pages'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN show_pdf_pages BOOLEAN NOT NULL DEFAULT TRUE")
            if not check_column_exists(cur, 'cloud_share_tokens', 'allow_report_pdf_download'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN allow_report_pdf_download BOOLEAN NOT NULL DEFAULT FALSE")
            if not check_column_exists(cur, 'cloud_share_tokens', 'show_images'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN show_images BOOLEAN NOT NULL DEFAULT TRUE")
            if not check_column_exists(cur, 'cloud_share_tokens', 'show_workflow_images'):
                cur.execute("ALTER TABLE cloud_share_tokens ADD COLUMN show_workflow_images BOOLEAN NOT NULL DEFAULT TRUE")
            cur.execute(
                """CREATE TABLE IF NOT EXISTS cloud_share_order_visibility (
                       token_hash VARCHAR(64) NOT NULL,
                       order_number VARCHAR(191) NOT NULL,
                       show_order BOOLEAN NOT NULL DEFAULT TRUE,
                       show_images BOOLEAN NULL,
                       show_workflow_images BOOLEAN NULL,
                       show_logistics BOOLEAN NULL,
                       updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                       PRIMARY KEY (token_hash, order_number),
                       INDEX idx_share_visibility_order (order_number)
                   )"""
            )
            try:
                if not check_column_exists(cur, "cloud_share_order_visibility", "show_logistics"):
                    cur.execute("ALTER TABLE cloud_share_order_visibility ADD COLUMN show_logistics BOOLEAN NULL")
            except Exception as exc:
                print(f"[WARN] optional show_logistics migration skipped: {type(exc).__name__}: {exc}")
            conn.commit()
            _share_columns_ready = True
        except Exception:
            conn.rollback(); raise
        finally:
            conn.close()


def _share_state(share):
    if not share:
        return 'not_found'
    if str(share.get('status') or '') != 'active':
        return 'revoked'
    expiry = share.get('expires_at')
    if expiry:
        parsed = _parse_dt(expiry)
        if parsed is None or datetime.utcnow() >= parsed:
            return 'expired'
    return 'active'



def _read_order_visibility(cur, token_hash):
    """Read the same full per-order policy for media and snapshot pages."""
    cur.execute(
        """SELECT order_number, show_order, show_images, show_workflow_images, show_logistics
           FROM cloud_share_order_visibility WHERE token_hash=?""", (token_hash,))
    return {
        str(item.get('order_number') or '').strip(): {
            'show_order': bool_default(item.get('show_order'), False),
            **{k: None if item.get(k) is None else bool_default(item[k])
               for k in ('show_images', 'show_workflow_images', 'show_logistics')},
        }
        for item in (get_row_dict(r, cur) or {} for r in cur.fetchall())
        if str(item.get('order_number') or '').strip()
    }


def _normalize_share_policy(share):
    """Keep cold snapshot and media policy semantics identical."""
    share['history_scope'] = _scope(share.get('history_scope'))
    share['status_filter_mode'] = _status_filter_mode(share.get('status_filter_mode'))
    share['include_cancelled'] = False
    for flag in ('show_pdf_pages', 'show_images', 'show_workflow_images'):
        share[flag] = bool_default(share.get(flag), True)
    share['allow_report_pdf_download'] = bool_default(share.get('allow_report_pdf_download'), False)
    return share


def _resolve_share(token):
    """One complete permission read and one non-sliding cache for a share."""
    token = str(token or '').strip()
    if not token:
        return None, 'not_found'
    cached = _cache_get(_share_cache, token)
    if cached is not None:
        share, _state = cached
        return copy.deepcopy(share), _share_state(share)

    _ensure_share_columns()
    token_hash = share_token_hash(token)
    conn = get_db_connection(); cur = get_cursor(conn)
    try:
        cur.execute("""SELECT token_hash, customer_key, mode, status, source_site, created_at,
                              expires_at, history_scope, status_filter_mode, include_cancelled,
                              show_pdf_pages, allow_report_pdf_download,
                              show_images, show_workflow_images
                       FROM cloud_share_tokens WHERE token_hash=? LIMIT 1""", (token_hash,))
        row = cur.fetchone()
        if not row:
            _cache_put(_share_cache, token, (None, 'not_found'), _SHARE_CACHE_TTL)
            return None, 'not_found'
        share = get_row_dict(row, cur) or {}
        share['order_visibility'] = _read_order_visibility(cur, token_hash)
    finally:
        conn.close()
    _normalize_share_policy(share)
    state = _share_state(share)
    _cache_put(_share_cache, token, (copy.deepcopy(share), state), _SHARE_CACHE_TTL)
    return share, state


def _error_response(state):
    if state == 'not_found': return Response('Enlace no encontrado.', 404, mimetype='text/plain')
    if state == 'expired': return Response('Este enlace ha expirado.', 410, mimetype='text/plain')
    return Response('Este enlace ya no está disponible.', 410, mimetype='text/plain')


def _months_ago_first(months):
    # SQLite's date('now', '-N months') keeps the day of month. Using the first
    # day on Render made its "current" share include extra completed workflows.
    now = datetime.utcnow()
    month0 = now.month - 1 - int(months)
    year, month = now.year + month0 // 12, month0 % 12 + 1
    day = now.day
    while day > 28:
        try:
            # SQLite compares against date('now', '-N months'), i.e. midnight.
            # Keeping the current clock time incorrectly drops completions from the
            # boundary day (for example 2026-06-06 on 2026-09-06).
            return now.replace(year=year, month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            day -= 1
    return now.replace(year=year, month=month, day=day, hour=0, minute=0, second=0, microsecond=0)


def _parse_dt(value):
    if not value: return None
    text = str(value).strip().replace('Z', '+00:00')
    try: return datetime.fromisoformat(text).replace(tzinfo=None)
    except Exception:
        try: return datetime.strptime(text[:10], '%Y-%m-%d')
        except Exception: return None


def _wf_visible(wf, scope, include_cancelled):
    status = str((wf or {}).get('status') or '').strip().upper()
    if status in {'CANCELLED', 'CANCELED', 'CANCELADO', 'CANCELADA', '已取消'}:
        return False
    if scope == 'all':
        return True
    if status != 'COMPLETED':
        return True
    timeline = list((wf or {}).get('timeline') or [])
    changed = _parse_dt(
        (wf or {}).get('last_status_change_date')
        or (timeline[-1].get('action_date') if timeline else None)
        or (wf or {}).get('updated_at')
    )
    if not changed:
        return False
    return changed >= _months_ago_first({'current':3,'6m':6,'12m':12}.get(scope, 3))


def _filter_space(space, share):
    """Project request-owned data using the complete per-link policy."""
    if not isinstance(space, dict):
        return space
    scope = _scope((share or {}).get('history_scope'))
    visibility = (share or {}).get('order_visibility') or {}
    filtered = []
    for order in list(space.get('orders') or []):
        order_number = str((order or {}).get('order_number') or '').strip()
        override = visibility.get(order_number, {}) if isinstance(visibility, dict) else {}
        override = override if isinstance(override, dict) else {}
        if override.get('show_order') is False:
            continue
        order_status = str((order or {}).get('order_status') or (order or {}).get('status') or '').strip().upper()
        if order_status and order_status != 'ACTIVE':
            continue
        show_logistics = bool_default(override.get('show_logistics'), True)
        workflows = list(order.get('workflows') or [])
        if workflows:
            visible = [wf for wf in workflows if _wf_visible(wf, scope, False)]
            if not visible:
                from services.order_cloud_service import _has_pending_pickup_logistics, _prepare_extra_pickup_order
                if not show_logistics or not _has_pending_pickup_logistics(order):
                    continue
                order = _prepare_extra_pickup_order(order, workflows)
            else:
                order['extra_pickup_only'] = False
                order['workflows'] = visible
                keys = {str(wf.get(k) or '').strip() for wf in visible
                        for k in ('workflow_key', 'workflow_number')} - {''}
                # Normal cards cannot expose media of an out-of-scope workflow.
                for field in ('assets', 'documents'):
                    order[field] = [item for item in (order.get(field) or [])
                                    if not str(item.get('workflow_key') or '').strip()
                                    or str(item.get('workflow_key') or '').strip() in keys]
        if not show_logistics:
            if order.get('extra_pickup_only'):
                continue
            order['logistics'] = []
        filtered.append(order)
    space['orders'] = filtered
    return filter_assets_in_space(space, share)


def _load_customer_space(customer_key):
    """Cache the fully asset-attached customer payload for a short period."""
    customer_key = str(customer_key or '').strip()
    cached = _cache_get(_space_cache, customer_key)
    if cached is not None:
        # JSON round-trip is unnecessary; caller only filters workflow lists for render.
        # Re-fetch shallow container copies below to avoid mutating cached top-level data.
        import copy
        return copy.deepcopy(cached)

    from services.order_cloud_service import get_customer_space
    from services.order_cloud_asset_service import attach_assets_to_space
    space = get_customer_space(customer_key)
    if not space:
        return None
    attach_assets_to_space(space)
    _cache_put(_space_cache, customer_key, space, _SPACE_CACHE_TTL)
    import copy
    return copy.deepcopy(space)


def _visible_asset(bundle, share, asset_key):
    """Use the exact wall projection for media, copying only its parent order."""
    customer = str(share.get('customer_key') or '').strip()
    for order in ((bundle or {}).get('space') or {}).get('orders') or []:
        if not isinstance(order, dict):
            continue
        if order.get('customer_key') and str(order['customer_key']) != customer:
            continue
        if not any(str(a.get('asset_key') or '').lower() == asset_key for a in order.get('assets') or []):
            continue
        space = _filter_space({'orders': [copy.deepcopy(order)]}, share)
        for visible in space.get('orders') or []:
            for asset in visible.get('assets') or []:
                if str(asset.get('asset_key') or '').lower() != asset_key:
                    continue
                if asset.get('customer_key') and str(asset['customer_key']) != customer:
                    continue
                if str(asset.get('order_number') or visible.get('order_number') or '') != str(visible.get('order_number') or ''):
                    continue
                if asset.get('object_key'):
                    return dict(asset, customer_key=customer, order_number=visible.get('order_number'))
    return None


def _asset_for_share(token, asset_key):
    asset_key = str(asset_key or '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{64}', asset_key):
        return None, None, Response('Archivo no encontrado.', 404, mimetype='text/plain')
    share, state = _resolve_share(token)
    if state != 'active':
        return share, None, _error_response(state)
    from services import order_public_share_multi_b2_page as page
    bundle = page._cache_get(page._space_cache, str(share.get('customer_key') or '').strip())
    if bundle is None:
        share, bundle, error = page._load_page_data(token)
        if error:
            return share, None, error
        if not share or _share_state(share) != 'active':
            return share, None, _error_response(_share_state(share))
    asset = _visible_asset(bundle, share, asset_key)
    if not asset:
        return share, None, Response('Archivo no encontrado.', 404, mimetype='text/plain')
    if 'thumb_object_key' not in asset:
        # Old snapshots can lack thumb metadata. Enrich only an already-visible
        # asset whose indexed identity still matches; never authorize by this query.
        from services.order_cloud_asset_service import get_asset
        current = get_asset(asset_key)
        identity = ('customer_key', 'order_number', 'workflow_key', 'sha256', 'object_key')
        if not current or any(str(current.get(k) or '') != str(asset.get(k) or '') for k in identity):
            return share, None, Response('Archivo no encontrado.', 404, mimetype='text/plain')
        for key in ('thumb_object_key', 'thumb_sha256', 'thumb_content_type', 'thumb_file_size', 'storage_backend'):
            asset[key] = current.get(key)
    return share, asset, None


def _presigned_get(asset, seconds=900):
    from services.order_cloud_asset_service import _b2_client, _b2_config
    cfg = _b2_config(); s3 = _b2_client(cfg)
    return s3.generate_presigned_url('get_object', Params={'Bucket': cfg['bucket_name'], 'Key': asset['object_key']}, ExpiresIn=int(seconds))


def _thumb_redirect(asset):
    from services.order_cloud_asset_service import _b2_client, _b2_config, _is_not_found
    from botocore.exceptions import ClientError
    cfg = _b2_config(); s3 = _b2_client(cfg)
    sha = str(asset.get('sha256') or '')
    thumb_key = f"order-cloud/thumbs/{sha[:2]}/{sha}.jpg"
    try:
        s3.head_object(Bucket=cfg['bucket_name'], Key=thumb_key)
    except ClientError as exc:
        if not _is_not_found(exc): raise
        original = s3.get_object(Bucket=cfg['bucket_name'], Key=asset['object_key'])['Body'].read()
        with Image.open(BytesIO(original)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ('RGB', 'L'): im = im.convert('RGB')
            elif im.mode == 'L': im = im.convert('RGB')
            im.thumbnail((480, 480), Image.Resampling.LANCZOS)
            out = BytesIO(); im.save(out, format='JPEG', quality=85, subsampling=0, optimize=True, progressive=True)
            body = out.getvalue()
        from services.order_b2_upload_lease_v388 import reserve_media_write
        reserve_media_write(cfg,thumb_key)
        s3.put_object(Bucket=cfg['bucket_name'], Key=thumb_key, Body=body, ContentType='image/jpeg', CacheControl='private, max-age=2592000')
    url = s3.generate_presigned_url('get_object', Params={'Bucket': cfg['bucket_name'], 'Key': thumb_key}, ExpiresIn=3600)
    resp = redirect(url, code=302); resp.headers['Cache-Control'] = 'private, max-age=1800'; return resp


def _create_scoped_share():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error: return auth_error
    _ensure_order_cloud_tables(); _ensure_share_columns()
    from services.order_cloud_service import create_live_share
    payload = request.get_json(silent=True) or {}
    scope = _scope(payload.get('history_scope'))
    status_filter_mode = _status_filter_mode(payload.get('status_filter_mode'))
    include_cancelled = bool(payload.get('include_cancelled'))
    try:
        result = create_live_share(payload.get('customer_key'), source_site=source_site,
                                   expires_hours=payload.get('expires_hours', 24),
                                   permanent=bool(payload.get('permanent', False)))
        token = result.pop('token'); token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        conn = get_db_connection(); cur = get_cursor(conn)
        try:
            cur.execute('UPDATE cloud_share_tokens SET history_scope=?, status_filter_mode=?, include_cancelled=? WHERE token_hash=?',
                        (scope, status_filter_mode, bool(include_cancelled), token_hash)); conn.commit()
        except Exception:
            conn.rollback(); raise
        finally: conn.close()
        expiry = result.get('expires_at'); result['expires_at'] = expiry.isoformat() if expiry else None
        result['history_scope'] = scope; result['status_filter_mode'] = status_filter_mode; result['include_cancelled'] = include_cancelled
        result['share_url'] = request.host_url.rstrip('/') + '/share/' + token
        return jsonify({'ok': True, 'result': result})
    except ValueError as exc: return jsonify({'ok':False,'error':str(exc)}), 400
    except Exception as exc: return jsonify({'ok':False,'error':str(exc)}), 500


def _update_share_settings():
    """Mutate display/range settings for the same public URL and invalidate hot caches."""
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error: return auth_error
    _ensure_order_cloud_tables(); _ensure_share_columns()
    payload = request.get_json(silent=True) or {}
    token = str(payload.get('token') or '').strip()
    if not token:
        return jsonify({'ok': False, 'error': 'token is required'}), 400
    token_hash = share_token_hash(token)
    scope = _scope(payload.get('history_scope'))
    status_filter_mode = _status_filter_mode(payload.get('status_filter_mode'))
    conn = get_db_connection(); cur = get_cursor(conn)
    try:
        cur.execute("SELECT customer_key FROM cloud_share_tokens WHERE token_hash=? AND status='active' LIMIT 1", (token_hash,))
        row = cur.fetchone()
        if not row:
            return jsonify({'ok': False, 'error': 'active share not found'}), 404
        customer_key = str((get_row_dict(row, cur) or {}).get('customer_key') or '')
        cur.execute("""UPDATE cloud_share_tokens
                       SET history_scope=?, status_filter_mode=?, include_cancelled=FALSE
                       WHERE token_hash=? AND status='active'""",
                    (scope, status_filter_mode, token_hash))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'ok': False, 'error': str(exc)}), 500
    finally:
        conn.close()

    with _cache_lock:
        _share_cache.pop(token, None)
    # The public page has several deliberate long-lived hot layers. Drop only this
    # token so the next request reads the final settings while keeping all other users hot.
    try:
        from services import order_public_share_multi_b2_page as page
        from services import order_customer_share_hot_cache as hot
        from services import order_share_render_cache as html_cache
        with page._cache_lock:
            page._token_cache.pop(token, None)
            hot._HASH_TOKEN_CACHE.pop(token_hash, None)
        with html_cache._LOCK:
            html_cache._TOKEN_HTML.pop(token_hash, None)
    except Exception as exc:
        print(f'[WARN] share settings cache invalidation skipped: {type(exc).__name__}: {exc}')
    return jsonify({'ok': True, 'result': {
        'share_id': token_hash, 'customer_key': customer_key,
        'history_scope': scope, 'status_filter_mode': status_filter_mode,
        'include_cancelled': False,
    }})


def _prune_customer_scope():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error: return auth_error
    _ensure_order_cloud_tables(); _ensure_share_columns()
    payload = request.get_json(silent=True) or {}
    customer = str(payload.get('customer_key') or '').strip(); allowed = {str(x).strip() for x in (payload.get('order_numbers') or []) if str(x).strip()}
    requested_scope = _scope(payload.get('history_scope')); requested_cancelled = bool(payload.get('include_cancelled'))
    if not customer: return jsonify({'ok':False,'error':'customer_key is required'}), 400
    conn = get_db_connection(); cur = get_cursor(conn)
    try:
        cur.execute("SELECT history_scope, include_cancelled FROM cloud_share_tokens WHERE customer_key=? AND status='active'", (customer,))
        for row in cur.fetchall():
            d = get_row_dict(row, cur) or {}; other_scope = _scope(d.get('history_scope'))
            if _SCOPE_RANK[other_scope] > _SCOPE_RANK[requested_scope] or (bool(d.get('include_cancelled')) and not requested_cancelled):
                return jsonify({'ok':True,'pruned':False,'reason':'broader_active_share'}), 200
        cur.execute('SELECT order_number FROM cloud_orders WHERE customer_key=?', (customer,))
        existing = [str((get_row_dict(r, cur) or {}).get('order_number') or '') for r in cur.fetchall()]
        stale = [x for x in existing if x and x not in allowed]
        for number in stale:
            cur.execute('UPDATE cloud_assets SET active=FALSE, updated_at=CURRENT_TIMESTAMP WHERE customer_key=? AND order_number=?', (customer, number))
            # Preserve the order/workflow history as evidence for later dual-target retirement.
            cur.execute('UPDATE cloud_orders SET active=FALSE WHERE order_number=? AND customer_key=?', (number, customer))
        conn.commit()
        with _cache_lock:
            _space_cache.pop(customer, None)
        return jsonify({'ok':True,'pruned':True,'deleted_orders':len(stale)})
    except Exception as exc:
        conn.rollback(); return jsonify({'ok':False,'error':str(exc)}), 500
    finally: conn.close()


@b2_test_bp.before_app_request
def _order_public_share_fast_interceptor():
    path = request.path or ''
    if path == '/api/order-cloud/share/create' and request.method == 'POST':
        return _create_scoped_share()
    if path == '/api/order-cloud/share/update' and request.method == 'POST':
        return _update_share_settings()
    if path == '/api/order-cloud/sync/customer-scope' and request.method == 'POST':
        return _prune_customer_scope()
    if not path.startswith('/share/') or path.startswith('/share/test'):
        return None
    parts = path.strip('/').split('/')
    if len(parts) < 2: return None
    token = parts[1]
    try:
        # Read-only freshness marker for an active customer link.
        # This is intentionally separate from the HTML/photo path, so it never
        # blocks the initial page paint or causes an ORDER image refresh.
        if len(parts) == 3 and parts[2] == 'sync-age' and request.method == 'GET':
            share, state = _resolve_share(token)
            if state != 'active':
                return jsonify(ok=False, error='link_unavailable'), 404
            from services.order_share_cn_access import _read_snapshot_update
            conn = get_db_connection()
            try:
                meta = _read_snapshot_update(conn)
            finally:
                conn.close()
            response = jsonify(ok=True, sync={
                'updated_epoch': meta.get('updated_epoch'),
                'status': meta.get('status'),
            })
            response.headers['Cache-Control'] = 'private, max-age=60'
            return response
        if len(parts) == 2 and request.method == 'GET':
            _ensure_order_cloud_tables()
            share, state = _resolve_share(token)
            if state != 'active': return _error_response(state)
            space = _load_customer_space(share.get('customer_key'))
            if not space: return Response('No hay información disponible.', 404, mimetype='text/plain')
            _filter_space(space, share)
            html = render_template('customer_share_live_fast.html', space=space, share=share, share_token=token)
            html = html.replace('img.src=img.dataset.thumb;', 'img.src=img.dataset.full;')
            html = html.replace('Las fotos grandes se cargan solo al abrirlas', 'Miniaturas rápidas · alta calidad al abrir')
            resp = Response(html, mimetype='text/html')
            resp.headers['Cache-Control'] = 'private, max-age=15'
            return resp
        if len(parts) == 4 and parts[2] in {'asset', 'image'} and request.method == 'GET':
            _share, asset, error = _asset_for_share(token, parts[3])
            if error: return error
            resp = redirect(_presigned_get(asset), code=302)
            resp.headers['Cache-Control']='private, max-age=300'
            return resp
        if len(parts) == 4 and parts[2] == 'thumb' and request.method == 'GET':
            _share, asset, error = _asset_for_share(token, parts[3])
            if error: return error
            return _thumb_redirect(asset)
    except Exception as exc:
        print(f'[WARN] ORDER public-share fast path failed: {exc}')
        return Response('Servicio temporalmente no disponible.', 503, mimetype='text/plain')
    return None
