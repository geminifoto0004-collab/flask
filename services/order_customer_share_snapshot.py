"""Persistent TiDB snapshot for fast ORDER public-share pages.

A public /share GET should not rebuild hundreds of ORDER/asset rows.  Keep one safe
JSON bundle per customer in TiDB and patch the existing page loader so a cache miss
needs one indexed token+snapshot row lookup.

The snapshot contains only cloud-safe render_payload fields and cloud_assets metadata.
It never contains image bytes, storage credentials, local paths, phone/payment/deposit
data, or the raw share token.
"""
from __future__ import annotations

from services.order_share_links import share_token_hash

import copy
import hashlib
import json
import os
import sys
import threading
import time

from database import get_cursor, get_db_connection, get_row_dict
from services import order_cloud_asset_service as _asset_service
from services import order_cloud_service as _cloud_service
from services import order_public_share_multi_b2_page as _page

_TABLE = "cloud_customer_share_snapshot"
_INIT_LOCK = threading.Lock()
_INITIALIZED = False
_TIMER_LOCK = threading.Lock()
_REFRESH_TIMERS = {}
_BUILD_SLOTS = threading.BoundedSemaphore(2)
_BUILD_LOCKS = {}
_BUILD_FAILURES = {}
_BUILD_PROGRESS = {}


def _reset_snapshot_coordination_after_fork():
    """Preloaded daemon threads do not survive Gunicorn's fork.

    Preserve completed data caches, but never inherit their occupied locks,
    semaphore permits, timer handles or in-flight build state into the worker.
    This callback performs no network access and starts no threads.
    """
    global _INIT_LOCK, _TIMER_LOCK, _BUILD_SLOTS, _BUILD_LOCKS
    global _REFRESH_TIMERS, _BUILD_FAILURES, _BUILD_PROGRESS
    _INIT_LOCK = threading.Lock()
    _TIMER_LOCK = threading.Lock()
    _BUILD_SLOTS = threading.BoundedSemaphore(2)
    _BUILD_LOCKS = {}
    _REFRESH_TIMERS = {}
    _BUILD_FAILURES = {}
    _BUILD_PROGRESS = {}
    _page._cache_lock = threading.RLock()
    # These modules may also have prewarmed under daemon-owned locks. Resolve
    # already-loaded modules only: importing or doing I/O in a fork hook is unsafe.
    for name, attributes in (
        ('services.order_share_render_cache', ('_LOCK', '_TABLE_LOCK')),
        ('services.order_public_share_fast', ('_cache_lock', '_share_columns_lock')),
        ('services.order_share_visibility_live_patch', ('_LOCK',)),
        ('services.order_share_image_source_patch', ('_LOCK',)),
        ('services.order_share_thumb_metadata_patch', ('_B2_RECOVERY_LOCK', '_B2_RECOVERY_SCHEDULE_LOCK')),
    ):
        module = sys.modules.get(name)
        if module is not None:
            for attribute in attributes:
                if hasattr(module, attribute):
                    setattr(module, attribute, threading.RLock())
    recovery = sys.modules.get('services.order_share_thumb_metadata_patch')
    if recovery is not None:
        recovery._B2_RECOVERY_PENDING = set()
        recovery._B2_RECOVERY_THREAD = None


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_snapshot_coordination_after_fork)

_ORIGINAL_SYNC_ORDER = _cloud_service.sync_order
_ORIGINAL_CREATE_LIVE_SHARE = _cloud_service.create_live_share


def _ensure_table():
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        conn = get_db_connection()
        cur = get_cursor(conn)
        try:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {_TABLE} (
                    customer_key VARCHAR(191) PRIMARY KEY,
                    payload LONGTEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_order_share_snapshot_updated (updated_at)
                )
                """
            )
            conn.commit()
            _INITIALIZED = True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _json_dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _decode_snapshot(raw):
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except Exception:
            return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    import hashlib
    value["_guest_snapshot_revision"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return value


def _load_build_rows(customer_key):
    """Rebuilt persisted snapshots carry the same thumb metadata as TiDB."""
    from services.order_share_thumb_metadata_patch import _queue_customer_asset_recovery
    _queue_customer_asset_recovery(customer_key)
    conn = get_db_connection(); cur = get_cursor(conn)
    try:
        cur.execute(
            """SELECT order_number, customer_key AS row_customer_key, customer_name,
                      order_status, order_date, expected_delivery_date, production_type,
                      product_name, product_code, pattern_code, quantity,
                      source_site AS row_source_site, updated_at AS row_updated_at, render_payload
               FROM cloud_orders
               WHERE customer_key=? AND active=TRUE
                 AND UPPER(COALESCE(NULLIF(TRIM(order_status),''),'ACTIVE'))='ACTIVE'
               ORDER BY order_date DESC, order_number DESC""",
            (customer_key,),
        )
        order_rows = [get_row_dict(row, cur) for row in cur.fetchall()]
        cur.execute(
            """SELECT a.asset_key, a.customer_key, a.order_number, a.workflow_key, a.asset_type,
                      a.sha256, a.object_key, a.content_type, a.file_size, a.display_name,
                      a.source_site, a.storage_backend,
                      a.thumb_object_key, a.thumb_sha256, a.thumb_content_type, a.thumb_file_size,
                      a.updated_at, a.created_at
               FROM cloud_assets a
               INNER JOIN cloud_orders o ON o.order_number=a.order_number
                                      AND o.customer_key=a.customer_key AND o.active=TRUE
                                      AND UPPER(COALESCE(NULLIF(TRIM(o.order_status),''),'ACTIVE'))='ACTIVE'
               WHERE a.customer_key=? AND a.active=TRUE AND a.customer_visible=TRUE
               ORDER BY a.order_number, a.created_at, a.asset_key""",
            (customer_key,),
        )
        return order_rows, [get_row_dict(row, cur) for row in cur.fetchall()]
    finally:
        conn.close()


def _build_bundle(customer_key):
    customer_key = str(customer_key or "").strip()
    if not customer_key:
        return None

    order_rows, assets = _load_build_rows(customer_key)
    if not order_rows:
        return None

    orders = []
    for db_row in order_rows:
        payload = _page._decode_payload(db_row.get("render_payload"))
        if payload is None:
            legacy = _page._legacy_bundle(customer_key, assets)
            if legacy:
                legacy["data_mode"] = "persistent-snapshot-legacy-source"
                legacy.pop("cache_state", None)
            return legacy
        orders.append(_page._normalize_order_payload(payload, db_row))

    orders.sort(
        key=lambda item: (
            str(item.get("order_date") or ""),
            str(item.get("order_number") or ""),
        ),
        reverse=True,
    )
    by_order = {str(order.get("order_number") or ""): order for order in orders}
    for asset in assets:
        parent = by_order.get(str(asset.get("order_number") or ""))
        if parent is not None:
            parent["assets"].append(asset)

    first = order_rows[0]
    customer = {
        "customer_key": customer_key,
        "customer_name": str(first.get("customer_name") or "").strip(),
        "updated_at": first.get("row_updated_at"),
    }
    source_hashes = {}
    for row in order_rows:
        raw = _page._decode_payload(row.get("render_payload"))
        if isinstance(raw, dict):
            canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"), default=str)
            source_hashes[str(row.get("order_number") or "").strip()] = hashlib.sha256(
                canonical.encode("utf-8")).hexdigest()
    return {
        "space": {"customer": customer, "orders": orders},
        "source_payload_hashes": source_hashes,
        "asset_count": len(assets),
        "asset_order_count": len(
            {str(asset.get("order_number") or "") for asset in assets if asset.get("order_number")}
        ),
        "data_mode": "persistent-snapshot",
    }


def _persist_snapshot(customer_key, bundle):
    _ensure_table()
    customer_key = str(customer_key or "").strip()
    conn = get_db_connection()
    cur = get_cursor(conn)
    try:
        if not bundle:
            cur.execute(f"DELETE FROM {_TABLE} WHERE customer_key=?", (customer_key,))
        else:
            payload = _json_dump({k:v for k,v in bundle.items() if k != "_guest_snapshot_revision"})
            cur.execute(f"SELECT customer_key FROM {_TABLE} WHERE customer_key=?", (customer_key,))
            if cur.fetchone():
                cur.execute(
                    f"UPDATE {_TABLE} SET payload=?, updated_at=CURRENT_TIMESTAMP WHERE customer_key=?",
                    (payload, customer_key),
                )
            else:
                cur.execute(
                    f"INSERT INTO {_TABLE} (customer_key, payload) VALUES (?, ?)",
                    (customer_key, payload),
                )
        conn.commit()
        if bundle:
            bundle["_guest_snapshot_revision"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _invalidate_local_cache(customer_key):
    customer_key = str(customer_key or "").strip()
    if not customer_key:
        return
    if not _page._cache_lock.acquire(timeout=0.25):
        raise RuntimeError('snapshot cache invalidation busy; retry shortly')
    try:
        _page._space_cache.pop(customer_key, None)
        stale_tokens = []
        for token, item in list(_page._token_cache.items()):
            try:
                share = item[1]
            except Exception:
                continue
            if str((share or {}).get("customer_key") or "").strip() == customer_key:
                stale_tokens.append(token)
        for token in stale_tokens:
            _page._token_cache.pop(token, None)
    finally:
        _page._cache_lock.release()



def _publish_snapshot(customer_key, bundle):
    """Publish committed data in the same per-customer critical section."""
    from services import order_customer_share_hot_cache as hot
    from services import order_share_direct_cover_cache as covers
    from services import order_share_render_cache as html_cache

    _invalidate_local_cache(customer_key)
    covers._drop_customer(customer_key)
    html_result = html_cache.refresh_customer_html(customer_key, bundle)
    if bundle:
        hot._cache_space(customer_key, bundle)
    return html_result


def rebuild_snapshot(customer_key):
    customer_key = str(customer_key or "").strip()
    if not customer_key:
        return None
    with _TIMER_LOCK:
        customer_lock = _BUILD_LOCKS.setdefault(customer_key, threading.Lock())
    # Concurrent batch/image callbacks cannot overwrite a newer snapshot with
    # a slower older build. Bound TiDB reads across customers as well.
    if not customer_lock.acquire(timeout=0.25):
        raise RuntimeError('snapshot refresh already running for this customer')
    slot = False
    started = time.monotonic()
    try:
        slot = _BUILD_SLOTS.acquire(timeout=0.25)
        if not slot:
            raise RuntimeError('snapshot refresh capacity busy; retry shortly')
        _BUILD_PROGRESS[customer_key] = {'stage': 'source_read', 'started_epoch': time.time()}
        print(f'[ORDER Snapshot] build start customer={customer_key}', flush=True)
        bundle = _build_bundle(customer_key)
        _BUILD_PROGRESS[customer_key]['stage'] = 'persist'
        print(f'[ORDER Snapshot] source ready customer={customer_key} '
              f'hashes={len((bundle or {}).get("source_payload_hashes") or {})} '
              f'mode={(bundle or {}).get("data_mode")} elapsed_s={time.monotonic()-started:.2f}', flush=True)
        _persist_snapshot(customer_key, bundle)
        print(f'[ORDER Snapshot] persisted customer={customer_key} elapsed_s={time.monotonic()-started:.2f}', flush=True)
    except Exception:
        customer_lock.release()
        raise
    finally:
        if slot:
            _BUILD_SLOTS.release()
    try:
        _BUILD_PROGRESS[customer_key]['stage'] = 'invalidate_cache'
        _BUILD_PROGRESS[customer_key]['html_cache'] = _publish_snapshot(customer_key, bundle)
        _BUILD_PROGRESS[customer_key]['stage'] = 'complete'
        return bundle
    finally:
        customer_lock.release()


def _refresh_worker(customer_key):
    retry_delay = 0
    try:
        rebuild_snapshot(customer_key)
        _BUILD_FAILURES.pop(customer_key, None)
    except Exception as exc:
        attempts = _BUILD_FAILURES.get(customer_key, 0) + 1
        _BUILD_FAILURES[customer_key] = attempts
        retry_delay = min(300, 5 * 2 ** min(attempts - 1, 6))
        if attempts == 1 or attempts % 5 == 0:
            print(f'[ORDER Snapshot] refresh waiting customer={customer_key} '
                  f'retry_s={retry_delay} reason={type(exc).__name__}: {exc}', flush=True)
    finally:
        with _TIMER_LOCK:
            if _REFRESH_TIMERS.get(customer_key) is threading.current_thread():
                _REFRESH_TIMERS.pop(customer_key, None)
                if retry_delay:
                    # Schedule under the timer lock so a newer mutation
                    # cannot be overwritten by this retry.
                    timer = threading.Timer(retry_delay, _refresh_worker, args=(customer_key,))
                    timer.daemon = True
                    _REFRESH_TIMERS[customer_key] = timer
                    timer.start()


def queue_snapshot_refresh(customer_key, delay=1.5, *, only_if_idle=False):
    """Debounce batch ORDER/image writes so hundreds of image registers rebuild once."""
    customer_key = str(customer_key or "").strip()
    if not customer_key:
        return
    if not only_if_idle:
        _invalidate_local_cache(customer_key)
    with _TIMER_LOCK:
        if only_if_idle and customer_key in _REFRESH_TIMERS:
            return False
        previous = _REFRESH_TIMERS.pop(customer_key, None)
        if previous is not None:
            try:
                previous.cancel()
            except Exception:
                pass
        timer = threading.Timer(float(delay), _refresh_worker, args=(customer_key,))
        timer.daemon = True
        _REFRESH_TIMERS[customer_key] = timer
        timer.start()
        return True


def _record_load_path(value):
    # Diagnostic only; snapshot helpers also run outside Flask requests.
    try:
        from flask import g, has_request_context
        if has_request_context():
            g._order_load_path = value
    except Exception:
        pass


def _snapshot_load_page_data(token):
    """Public hot/cold path: in-process HIT or one token+snapshot TiDB row."""
    from services import order_public_share_fast as fast

    token = str(token or "").strip()
    if not token:
        return None, None, _page.Response(
            "Enlace no encontrado.", 404, mimetype="text/plain"
        )

    cached_share = _page._cache_get(_page._token_cache, token)
    if cached_share is not None:
        share, error = _page._validate_share(cached_share)
        if error:
            return share, None, error
        customer_key = str(share.get("customer_key") or "").strip()
        cached_bundle = _page._cache_get(_page._space_cache, customer_key)
        if cached_bundle is not None:
            bundle = copy.deepcopy(cached_bundle)
            bundle["cache_state"] = "HIT"
            _record_load_path("snapshot-memory-hit")
            return share, bundle, None

    token_hash = share_token_hash(token)
    try:
        fast._ensure_share_columns()
        conn = get_db_connection()
        cur = get_cursor(conn)
        try:
            cur.execute(
                f"""SELECT s.token_hash, s.customer_key, s.mode, s.status, s.source_site,
                           s.created_at, s.expires_at, s.history_scope, s.status_filter_mode,
                           s.show_pdf_pages, s.allow_report_pdf_download, s.show_images,
                           s.show_workflow_images, s.include_cancelled,
                           p.payload AS snapshot_payload
                    FROM cloud_share_tokens s
                    LEFT JOIN {_TABLE} p ON p.customer_key=s.customer_key
                    WHERE s.token_hash=? LIMIT 1""",
                (token_hash,),
            )
            row = cur.fetchone()
            data = dict(get_row_dict(row, cur) or {}) if row else None
            # Keep the large snapshot out of token/permission caches. The policy
            # and snapshot are obtained on the same selected TiDB connection.
            raw_snapshot = data.pop("snapshot_payload", None) if data else None
            state = fast._share_state(data)
            if state != "active":
                return data, None, fast._error_response(state)
            if str(data.get("token_hash") or "") != token_hash:
                return None, None, _page.Response(
                    "Servicio temporalmente no disponible.", 503, mimetype="text/plain"
                )
            data["order_visibility"] = fast._read_order_visibility(cur, token_hash)
            fast._normalize_share_policy(data)
        finally:
            conn.close()
    except Exception as exc:
        print(f"[WARN] ORDER share snapshot read unavailable: {type(exc).__name__}: {exc}")
        return None, None, _page.Response("Servicio temporalmente no disponible.", 503, mimetype="text/plain")

    share, error = _page._validate_share(data)
    if error:
        return share, None, error

    customer_key = str((share or {}).get("customer_key") or "").strip()
    bundle = _decode_snapshot(raw_snapshot)
    if not bundle:
        # A confirmed missing snapshot must read source rows, not reuse a prior
        # worker cache after the last order has been removed.
        share, bundle, error = _page._bundle_from_rows(_page._single_roundtrip_rows(token))
        if error:
            return share, bundle, error
        if bundle:
            queue_snapshot_refresh(customer_key, delay=0.05)
            bundle = copy.deepcopy(bundle)
            bundle["data_mode"] = "snapshot-bootstrap-fallback"
            bundle["cache_state"] = "MISS"
        _record_load_path("snapshot-bootstrap-fallback")
        return share, bundle, None

    # _decode_snapshot already returns request-owned data. Only the copy
    # stored in the shared cache needs isolation from request mutations.
    bundle["data_mode"] = "persistent-snapshot-one-row"
    bundle["cache_state"] = "MISS"
    # Seed the existing complete policy cache, not the partial startup
    # hash cache. The final visibility wrapper still checks _resolve_share.
    # Use its original non-sliding 10s lease; never extend permission TTL.
    fast._cache_put(fast._share_cache, token, (copy.deepcopy(data), "active"), fast._SHARE_CACHE_TTL)
    _page._cache_put(_page._token_cache, token, dict(share), _page._TOKEN_TTL)
    hot_bundle = copy.deepcopy(bundle)
    hot_bundle["cache_state"] = "HIT"
    _page._cache_put(_page._space_cache, customer_key, hot_bundle, _page._SPACE_TTL)
    _record_load_path("snapshot-policy-same-connection")
    return share, bundle, None


def _lookup_deleted_customer(payload):
    customer_key = str((payload or {}).get("customer_key") or "").strip()
    if customer_key:
        return customer_key
    order_number = str((payload or {}).get("order_number") or "").strip()
    if not order_number:
        return ""
    conn = get_db_connection()
    cur = get_cursor(conn)
    try:
        cur.execute(
            "SELECT customer_key FROM cloud_orders WHERE order_number=? LIMIT 1",
            (order_number,),
        )
        row = cur.fetchone()
        data = get_row_dict(row, cur) if row else {}
        return str((data or {}).get("customer_key") or "").strip()
    finally:
        conn.close()


def _sync_order_with_snapshot(payload, source_site=None):
    payload = payload or {}
    old_customer_key = (
        _lookup_deleted_customer(payload) if payload.get("_deleted") else ""
    )
    result = _ORIGINAL_SYNC_ORDER(payload, source_site=source_site)
    customer_key = str(
        (result or {}).get("customer_key")
        or old_customer_key
        or payload.get("customer_key")
        or payload.get("customer_name")
        or ""
    ).strip()
    queue_snapshot_refresh(customer_key)
    return result


def _create_live_share_with_snapshot(customer_key, *args, **kwargs):
    # Keep this wrapper signature future-proof. create_live_share has gained
    # share-visibility options over time (history_scope, status_filter_mode,
    # show_pdf_pages, allow_report_pdf_download, show_images, ...).  The
    # snapshot hook must never become a second schema that can reject a valid
    # create call; pass every argument through unchanged to the real service.
    result = _ORIGINAL_CREATE_LIVE_SHARE(customer_key, *args, **kwargs)
    # The token is already committed. Snapshot assembly must not delay its URL.
    try:
        queue_snapshot_refresh(customer_key)
    except Exception as exc:
        print(
            f"[WARN] ORDER share snapshot create warmup failed: "
            f"{type(exc).__name__}: {exc}"
        )
    return result


def _patch_asset_writers():
    original = getattr(_asset_service, "_upsert_asset_metadata", None)
    if callable(original) and not getattr(original, "_order_snapshot_wrapped", False):
        def wrapped_asset_upsert(*args, **kwargs):
            result = original(*args, **kwargs)
            queue_snapshot_refresh((result or {}).get("customer_key"))
            return result

        wrapped_asset_upsert._order_snapshot_wrapped = True
        _asset_service._upsert_asset_metadata = wrapped_asset_upsert

    try:
        from services import order_cloud_direct_multi_b2 as direct_multi
    except Exception:
        direct_multi = None
    if direct_multi is not None:
        direct_original = getattr(direct_multi, "_upsert_registered_asset", None)
        if callable(direct_original) and not getattr(
            direct_original, "_order_snapshot_wrapped", False
        ):
            def wrapped_direct_upsert(*args, **kwargs):
                result = direct_original(*args, **kwargs)
                queue_snapshot_refresh((result or {}).get("customer_key"))
                return result

            wrapped_direct_upsert._order_snapshot_wrapped = True
            direct_multi._upsert_registered_asset = wrapped_direct_upsert


def _snapshot_timestamp(value):
    from datetime import datetime, timezone
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _startup_snapshot_plan():
    """Read metadata only; existing snapshots do not need another full payload build."""
    _ensure_table()
    conn = get_db_connection()
    cur = get_cursor(conn)
    try:
        cur.execute(f"""SELECT s.customer_key, p.updated_at AS snapshot_updated_at,
                               LENGTH(p.payload) AS payload_size
                        FROM (SELECT DISTINCT customer_key FROM cloud_share_tokens
                              WHERE status='active' AND customer_key IS NOT NULL
                                AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)) s
                        LEFT JOIN {_TABLE} p ON p.customer_key=s.customer_key""")
        rows = [get_row_dict(row, cur) or {} for row in cur.fetchall()]
        keys = [str(row.get('customer_key') or '').strip() for row in rows]
        sources = {'cloud_orders': {}, 'cloud_assets': {}}
        for offset in range(0, len(keys), 100):
            batch = keys[offset:offset + 100]
            placeholders = ','.join('?' for _ in batch)
            for table in sources:
                cur.execute(f"""SELECT customer_key, MAX(updated_at) AS source_updated_at,
                                       COUNT(*) AS source_count
                                FROM {table} WHERE customer_key IN ({placeholders})
                                GROUP BY customer_key""", tuple(batch))
                for raw in cur.fetchall():
                    item = get_row_dict(raw, cur) or {}
                    sources[table][str(item.get('customer_key') or '')] = item
        pending, reused = [], 0
        for row, key in zip(rows, keys):
            if not key:
                continue
            stamp = _snapshot_timestamp(row.get('snapshot_updated_at'))
            order = sources['cloud_orders'].get(key) or {}
            source_rows = [sources[table].get(key) or {} for table in sources]
            known = all(not item.get('source_count') or _snapshot_timestamp(item.get('source_updated_at')) > 0 for item in source_rows)
            latest = max((_snapshot_timestamp(item.get('source_updated_at')) for item in source_rows), default=0)
            fresh = (stamp > 0 and int(row.get('payload_size') or 0) > 2
                     and int(order.get('source_count') or 0) > 0 and known and latest <= stamp)
            if fresh:
                reused += 1
            else:
                pending.append(key)
        return pending, reused, len(keys)
    finally:
        conn.close()


def _backfill_active_shares():
    # Give foreground reads a startup grace period. Mutations keep their normal
    # immediate/debounced refresh path, and missing public snapshots still fall back.
    time.sleep(15)
    try:
        started = time.monotonic()
        keys, reused, total = _startup_snapshot_plan()
        queued = 0
        for index, key in enumerate(keys):
            # Do not postpone a refresh already requested by an actual mutation.
            queued += bool(queue_snapshot_refresh(key, delay=1.5 + index * 3, only_if_idle=True))
        print(f'[ORDER Snapshot] startup metadata plan total={total} reused={reused} '
              f'needs_refresh={len(keys)} queued={queued} elapsed_s={time.monotonic()-started:.2f}', flush=True)
    except Exception as exc:
        print(f"[WARN] ORDER share snapshot startup skipped: {type(exc).__name__}: {exc}")


def install():
    _page._load_page_data = _snapshot_load_page_data
    _cloud_service.sync_order = _sync_order_with_snapshot
    _cloud_service.create_live_share = _create_live_share_with_snapshot
    _patch_asset_writers()
    thread = threading.Thread(
        target=_backfill_active_shares,
        name="order-share-snapshot-backfill",
        daemon=True,
    )
    thread.start()


install()

