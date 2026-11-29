"""Explicit, bounded Secondary -> Primary migration; never delete source objects.

Preview reads TiDB1 and TiDB2 only. Execute copies and verifies one asset (WEB
and recorded thumbnail), then changes only its backend in both exact targets.
There is no automatic job, no shared-token change and no delete operation.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading

PRIMARY = "b2_primary"
SECONDARY = "b2_secondary"
TARGETS = ("TIDB1", "TIDB2")
MAX_WEB_BYTES = 15 * 1024 * 1024
MAX_THUMB_BYTES = 3 * 1024 * 1024
MAX_ROWS = 2000
FIELDS = ("asset_key", "customer_key", "order_number", "workflow_key", "sha256",
          "object_key", "content_type", "file_size", "thumb_object_key",
          "thumb_sha256", "thumb_content_type", "thumb_file_size", "customer_visible")
_COLUMNS = ", ".join(FIELDS + ("storage_backend",))
_LOCK = threading.Lock()
_SHA = re.compile(r"[0-9a-f]{64}\Z")


class MigrationError(RuntimeError):
    """Fixed, safe error codes (never credentials or signed URLs)."""


def require(condition, code):
    if not condition:
        raise MigrationError(code)


def identity(row):
    return {field: row.get(field) for field in FIELDS}


def read_target(target, customer_key):
    from database import get_db_connection_for_target, get_cursor, get_row_dict
    conn = get_db_connection_for_target(target)
    try:
        cur = get_cursor(conn)
        cur.execute(f"""SELECT {_COLUMNS} FROM cloud_assets
                       WHERE customer_key=? AND active=TRUE AND asset_type='IMAGE'
                       ORDER BY asset_key LIMIT {MAX_ROWS + 1}""", (customer_key,))
        rows = [get_row_dict(r, cur) for r in cur.fetchall()]
        require(len(rows) <= MAX_ROWS, "customer_catalog_too_large")
        return rows
    finally:
        conn.close()


def plan_from_rows(customer_key, snapshots):
    require(set(snapshots) == set(TARGETS), "both_tidb_required")
    catalogs = {}
    for target in TARGETS:
        rows = snapshots[target]
        result = {}
        for row in rows:
            key = str(row.get("asset_key") or "")
            require(bool(key) and row.get("customer_key") == customer_key
                    and key not in result and row.get("storage_backend") in (PRIMARY, SECONDARY),
                    "invalid_asset_catalog")
            result[key] = row
        catalogs[target] = result
    a, b = (catalogs[t] for t in TARGETS)
    require(set(a) == set(b), "tidb_asset_catalog_conflict")
    for key in a:
        require(identity(a[key]) == identity(b[key]), "tidb_asset_metadata_conflict")
    candidates = sorted(k for k in a if any(catalogs[t][k]["storage_backend"] == SECONDARY for t in TARGETS))
    counts = {t: sum(r["storage_backend"] == SECONDARY for r in catalogs[t].values()) for t in TARGETS}
    if not candidates:
        return {"customer_key": customer_key, "remaining": 0, "secondary_counts": counts,
                "asset": None, "plan_id": None}
    row = identity(a[candidates[0]])
    backends = {t: catalogs[t][candidates[0]]["storage_backend"] for t in TARGETS}
    payload = {"asset": row, "backends": backends}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str,
                                      separators=(",", ":")).encode()).hexdigest()
    return {"customer_key": customer_key, "remaining": len(candidates), "secondary_counts": counts,
            "asset": row, "backends": backends, "plan_id": digest}


def preview(customer_key):
    customer_key = str(customer_key or "").strip()
    require(0 < len(customer_key) <= 191, "invalid_customer")
    snapshots = {}
    for target in TARGETS:
        try:
            snapshots[target] = read_target(target, customer_key)
        except MigrationError:
            raise
        except Exception:
            raise MigrationError(target.lower() + "_read_failed") from None
    return plan_from_rows(customer_key, snapshots)


def _specs(row):
    from services.order_cloud_asset_service import _object_key, _validate_content_type
    from services.order_cloud_customer_storage import stable_object_key
    from services.order_cloud_direct_multi_b2 import _scoped_object_key
    from services.order_cloud_direct_b2 import _thumb_object_key
    sha = str(row.get("sha256") or "").lower()
    require(bool(_SHA.fullmatch(sha)), "invalid_web_sha")
    typ = _validate_content_type(row.get("content_type"))
    key = row.get("object_key")
    require(key in {_object_key(sha, typ),
                    stable_object_key(row["customer_key"], sha, typ),
                    _scoped_object_key(row["customer_key"], row["order_number"],
                                       row["workflow_key"], sha, typ)}, "unrecognized_web_key")
    size = int(row.get("file_size") or 0)
    require(0 < size <= MAX_WEB_BYTES, "web_size_outside_limit")
    specs = [(key, typ, sha, size, MAX_WEB_BYTES)]
    thumb_key = row.get("thumb_object_key")
    if thumb_key:
        require(thumb_key == _thumb_object_key(sha), "invalid_thumb_key")
        thumb_sha = str(row.get("thumb_sha256") or "").lower() or None
        require(thumb_sha is None or bool(_SHA.fullmatch(thumb_sha)), "invalid_thumb_sha")
        thumb_size = int(row.get("thumb_file_size") or 0)
        require(0 <= thumb_size <= MAX_THUMB_BYTES, "thumb_size_outside_limit")
        require(row.get("thumb_content_type") in (None, "", "image/jpeg"), "invalid_thumb_type")
        specs.append((thumb_key, "image/jpeg", thumb_sha, thumb_size, MAX_THUMB_BYTES))
    elif any(row.get(f) for f in ("thumb_sha256", "thumb_content_type", "thumb_file_size")):
        raise MigrationError("incomplete_thumbnail_metadata")
    return specs


def _read_object(client_cfg, key, max_bytes, is_missing):
    client, cfg = client_cfg
    try:
        response = client.get_object(Bucket=cfg["bucket_name"], Key=key)
    except Exception as exc:
        if is_missing(exc):
            return None
        raise MigrationError("b2_read_unconfirmed") from None
    body = response["Body"]
    try:
        data = body.read(max_bytes + 1)
    except Exception:
        raise MigrationError("b2_read_unconfirmed") from None
    finally:
        body.close()
    require(isinstance(data, bytes) and 0 < len(data) <= max_bytes, "b2_object_size_invalid")
    return data


def _verify(data, digest, size):
    require(data is not None, "b2_object_missing")
    require(not size or len(data) == size, "b2_size_mismatch")
    actual = hashlib.sha256(data).hexdigest()
    require(digest is None or actual == digest, "b2_sha_mismatch")
    return actual


def ensure_primary(primary, secondary, spec, is_missing):
    """Create only if absent; never overwrite an existing conflicting key."""
    key, content_type, digest, size, limit = spec
    existing = _read_object(primary, key, limit, is_missing)
    # Known WEB/thumbnail digest allows recovery even if Secondary is capped.
    if existing is not None and digest:
        _verify(existing, digest, size)
        return "reused_verified"
    source = _read_object(secondary, key, limit, is_missing)
    actual = _verify(source, digest, size)
    if existing is not None:
        _verify(existing, actual, len(source))
        return "reused_verified"
    client, cfg = primary
    try:
        # Conditional creation is mandatory. If B2/SDK does not support it,
        # fail closed instead of falling back to an unconditional overwrite.
        client.put_object(Bucket=cfg["bucket_name"], Key=key, Body=source,
                          ContentType=content_type, IfNoneMatch="*")
    except Exception as exc:
        status = ((getattr(exc, "response", {}) or {}).get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if status != 412:
            raise MigrationError("primary_conditional_put_unconfirmed") from None
    readback = _read_object(primary, key, limit, is_missing)
    _verify(readback, actual, len(source))
    return "copied_or_concurrent_verified"


def switch_target(target, row):
    """Short exact-target transaction, only backend and updated_at change."""
    from database import get_db_connection_for_target, get_cursor, get_row_dict
    conn = get_db_connection_for_target(target)
    try:
        cur = get_cursor(conn)
        cur.execute(f"""SELECT {_COLUMNS} FROM cloud_assets
                        WHERE asset_key=? AND active=TRUE AND asset_type='IMAGE' FOR UPDATE""",
                    (row["asset_key"],))
        current = get_row_dict(cur.fetchone(), cur)
        require(current and identity(current) == row, "asset_changed_before_index_update")
        require(current["storage_backend"] in (PRIMARY, SECONDARY), "invalid_current_backend")
        cur.execute("SELECT asset_key FROM cloud_asset_upload_intent WHERE asset_key=? LIMIT 1",
                    (row["asset_key"],))
        require(not cur.fetchone(), "pending_upload_intent")
        if current["storage_backend"] == SECONDARY:
            cur.execute("""UPDATE cloud_assets SET storage_backend=?, updated_at=CURRENT_TIMESTAMP
                           WHERE asset_key=? AND storage_backend=? AND active=TRUE""",
                        (PRIMARY, row["asset_key"], SECONDARY))
            require(cur.rowcount == 1, "index_update_unconfirmed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_one(customer_key, plan_id, *, preview_fn=preview, switch_fn=switch_target,
                specs_fn=_specs, clients_fn=None, is_missing=None, refresh_fn=None):
    """Explicit one-asset run. Partial commits are safe because both copies remain."""
    require(_LOCK.acquire(blocking=False), "migration_already_running")
    try:
        plan = preview_fn(customer_key)
        require(plan["asset"] is not None and plan["plan_id"] == plan_id, "preview_changed")
        row = plan["asset"]
        if clients_fn is None or is_missing is None:
            from services.order_cloud_asset_service import _backend_client, _is_not_found
            clients_fn = clients_fn or _backend_client
            is_missing = is_missing or _is_not_found
        primary, secondary = clients_fn(PRIMARY), clients_fn(SECONDARY)
        require(primary[1]["bucket_name"] != secondary[1]["bucket_name"]
                or primary[1].get("endpoint") != secondary[1].get("endpoint"), "same_bucket_configuration")
        copies = []
        for spec in specs_fn(row):
            copies.append(ensure_primary(primary, secondary, spec, is_missing))
        # Verify both catalogs again before changing either pointer.
        require(preview_fn(customer_key)["plan_id"] == plan_id, "preview_changed_after_copy")
        states = {target: "not_attempted" for target in TARGETS}
        for target in TARGETS:
            try:
                switch_fn(target, row)
                states[target] = "confirmed_primary"
            except Exception:
                states[target] = "not_confirmed"
                break
        complete = all(states.get(t) == "confirmed_primary" for t in TARGETS)
        refresh = "not_queued"
        if any(value == "confirmed_primary" for value in states.values()):
            try:
                if refresh_fn is None:
                    from services.order_public_share_fast import invalidate_asset_cache, invalidate_customer_space_cache
                    from services.order_share_render_cache import invalidate_customer_html_cache
                    from services.order_customer_share_snapshot import queue_snapshot_refresh
                    invalidate_asset_cache([row["asset_key"]])
                    invalidate_customer_space_cache(customer_key)
                    invalidate_customer_html_cache(customer_key, purge_persisted=True)
                    queue_snapshot_refresh(customer_key)
                else:
                    refresh_fn(customer_key)
                refresh = "queued"
            except Exception:
                refresh = "refresh_unconfirmed"
        return {"complete": complete, "targets": states, "objects": copies,
                "refresh": refresh, "source_deleted": False, "asset_key": row["asset_key"]}
    finally:
        _LOCK.release()
