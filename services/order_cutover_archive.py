"""V404 scoped, authenticated, fail-closed ORDER B2 share recovery.

Disabled for mutations by default. No database switches, no image writes,
no inactive TiDB reads. Never accepts a local cached URL as authorization.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from flask import jsonify, request
from blueprints.b2_test_bp import b2_test_bp, _order_cloud_auth_source
from database import get_cursor, get_db_connection, get_row_dict
from tidb_targets import selected_target, valid_target, failover_enabled, mirror_enabled

PREFIX = "order-cloud/cutover/share-archive/v1/"
HASH = re.compile(r"[a-f0-9]{64}\Z")
AAD = b"XINGWANG-ORDER-CUTOVER-SHARE-v1"
LIMIT = 2500


def _authorized():
    _, gate = _order_cloud_auth_source()
    if gate:
        return gate
    from services.order_desktop_grant import authorized
    key = (os.environ.get("ORDER_SYNC_CHECKPOINT_KEY") or "").strip()
    candidate = request.headers.get("X-Order-Checkpoint-Key") or ""
    if authorized("replicas:verify-repair") or (len(key) >= 24 and hmac.compare_digest(candidate, key)):
        return None
    return jsonify({"ok": False, "error": "desktop_sync_grant_required"}), 401


def _target(expected=None):
    target = selected_target()
    if not valid_target(target) or failover_enabled() or mirror_enabled():
        raise ValueError("cutover_requires_single_target")
    if expected and expected != target:
        raise ValueError("target_changed")
    return target


def _enabled():
    return (os.environ.get("ORDER_CUTOVER_RECOVERY_ENABLED") or "").strip().lower() in ("1", "true", "yes")


def _cipher_key():
    secret = (os.environ.get("ORDER_CUTOVER_ARCHIVE_KEY") or
              os.environ.get("ORDER_SYNC_API_KEY") or "").strip()
    if len(secret) < 24:
        raise ValueError("archive_encryption_key_missing")
    return hashlib.sha256(b"XINGWANG-CUTOVER-ENCRYPTION-v1\0" + secret.encode()).digest()


def _bucket():
    from services.order_cloud_asset_service import _backend_client
    return _backend_client("b2_primary")


def _object(sid):
    if not HASH.fullmatch(str(sid)):
        raise ValueError("invalid_share_id")
    return PREFIX + sid + ".json.enc"


def _read(sid):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    client, config = _bucket()
    try:
        response = client.get_object(Bucket=config["bucket_name"], Key=_object(sid))
    except Exception as exc:
        code = str((getattr(exc, "response", {}) or {}).get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    body = response["Body"]
    try:
        raw = body.read(131329)
    finally:
        body.close()
    if len(raw) < 34 or len(raw) > 131328 or not raw.startswith(b"OCUT1"):
        raise ValueError("archive_size_or_format_invalid")
    item = json.loads(AESGCM(_cipher_key()).decrypt(raw[5:17], raw[17:], AAD))
    if (not isinstance(item, dict) or item.get("version") != 1 or
            item.get("share_id") != sid or
            hashlib.sha256(str(item.get("token") or "").encode()).hexdigest() != sid):
        raise ValueError("archive_identity_invalid")
    return item


def _list_ids():
    client, config = _bucket()
    cursor = None
    result = set()
    while True:
        kwargs = {"Bucket": config["bucket_name"], "Prefix": PREFIX, "MaxKeys": 500}
        if cursor:
            kwargs["ContinuationToken"] = cursor
        page = client.list_objects_v2(**kwargs)
        for obj in page.get("Contents") or ():
            key = str(obj.get("Key") or "")
            if key.startswith(PREFIX) and key.endswith(".json.enc"):
                sid = key[len(PREFIX):-9]
                if HASH.fullmatch(sid):
                    result.add(sid)
                    if len(result) > LIMIT:
                        raise ValueError("archive_count_exceeded")
        if not page.get("IsTruncated"):
            return sorted(result)
        cursor = page.get("NextContinuationToken")
        if not cursor:
            raise ValueError("archive_pagination_invalid")


def _row(conn, sid):
    cur = get_cursor(conn)
    cur.execute("""SELECT token_hash, customer_key, mode, status, source_site,
                  history_scope, status_filter_mode, include_cancelled, expires_at, show_pdf_pages,
                  allow_report_pdf_download, show_images, show_workflow_images
                  FROM cloud_share_tokens WHERE token_hash=?""", (sid,))
    raw = cur.fetchone()
    return get_row_dict(raw, cur) if raw else None


def _expiry(value):
    if not value:
        return 0
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _policy(conn, sid):
    cur = get_cursor(conn)
    cur.execute("""SELECT order_number, show_order, show_images, show_workflow_images,
                   show_logistics FROM cloud_share_order_visibility WHERE token_hash=?""", (sid,))
    result = {}
    for raw in cur.fetchall() or ():
        row = get_row_dict(raw, cur) or {}
        order = str(row.get("order_number") or "").strip()
        if order:
            result[order] = {k: (None if row.get(k) is None else bool(row.get(k)))
                             for k in ("show_order", "show_images", "show_workflow_images", "show_logistics")}
    return result


def _save(item):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    encoded = json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode()
    if len(encoded) > 131072:
        raise ValueError("archive_too_large")
    encrypted = b"OCUT1" + nonce + AESGCM(_cipher_key()).encrypt(nonce, encoded, AAD)
    client, config = _bucket()
    client.put_object(Bucket=config["bucket_name"], Key=_object(item["share_id"]),
                      Body=encrypted, ContentType="application/octet-stream",
                      CacheControl="private,no-store")


def _capture(token):
    token = str(token or "").strip()
    if not 24 <= len(token) <= 256 or "/" in token:
        raise ValueError("invalid_raw_token")
    sid = hashlib.sha256(token.encode()).hexdigest()
    target = _target()
    from services.order_share_admin_runtime_patch import _ensure_columns
    _ensure_columns()
    conn = get_db_connection()
    try:
        if str(getattr(conn, "active_target", target)) != target:
            raise ValueError("target_changed")
        row = _row(conn, sid)
        if row is None:
            raise ValueError("share_missing")
        item = {"version": 1, "share_id": sid, "token": token,
                "customer_key": str(row.get("customer_key") or ""),
                "source_site": str(row.get("source_site") or "ORDER"),
                "status": str(row.get("status") or "revoked").lower(),
                "history_scope": str(row.get("history_scope") or "current"),
                "status_filter_mode": str(row.get("status_filter_mode") or "simple"),
                "include_cancelled": bool(row.get("include_cancelled", False)),
                "expires_at_epoch": _expiry(row.get("expires_at")),
                "show_pdf_pages": bool(row.get("show_pdf_pages", True)),
                "allow_report_pdf_download": bool(row.get("allow_report_pdf_download", False)),
                "show_images": bool(row.get("show_images", True)),
                "show_workflow_images": bool(row.get("show_workflow_images", True)),
                "order_visibility": _policy(conn, sid)}
    finally:
        conn.close()
    if not item["customer_key"]:
        raise ValueError("customer_missing")
    prior = _read(sid)
    if prior and prior.get("status") == "revoked" and item["status"] == "active":
        raise ValueError("revoked_tombstone_cannot_reactivate")
    _save(item)
    return {"share_id": sid, "status": item["status"]}


def _restore_one(conn, item):
    sid = item["share_id"]
    row = _row(conn, sid)
    if item.get("status") != "active":
        return "inactive"
    expires = int(item.get("expires_at_epoch") or 0)
    if expires and expires <= int(time.time()):
        return "inactive"
    if row:
        # Never change an existing row; a revoked or conflicting row blocks restoration.
        if str(row.get("status")) != "active" or str(row.get("customer_key")) != item["customer_key"]:
            return "conflict"
        if _policy(conn, sid) != (item.get("order_visibility") or {}):
            return "conflict"
        if _expiry(row.get("expires_at")) != expires:
            return "conflict"
        for key in ("history_scope", "status_filter_mode", "show_images",
                    "show_workflow_images", "show_pdf_pages", "allow_report_pdf_download",
                    "include_cancelled"):
            actual = row.get(key)
            wanted = item.get(key)
            if isinstance(actual, (int, bool)):
                actual = bool(actual)
            if actual != wanted:
                return "conflict"
        return "existing"
    cur = get_cursor(conn)
    cur.execute("SELECT customer_key FROM cloud_customers WHERE customer_key=?", (item["customer_key"],))
    if not cur.fetchone():
        return "customer_missing"
    date = datetime.fromtimestamp(expires, timezone.utc).replace(tzinfo=None) if expires else None
    try:
        cur.execute("""INSERT INTO cloud_share_tokens
           (token_hash, customer_key, mode, status, source_site, history_scope,
            status_filter_mode, include_cancelled, expires_at, show_pdf_pages,
            allow_report_pdf_download, show_images, show_workflow_images)
            VALUES (?,?,'LIVE','active',?,?,?,?,?,?,?,?,?)""",
            (sid, item["customer_key"], item.get("source_site") or "ORDER",
             item.get("history_scope") or "current", item.get("status_filter_mode") or "simple",
             bool(item.get("include_cancelled", False)), date, bool(item.get("show_pdf_pages")), bool(item.get("allow_report_pdf_download")),
             bool(item.get("show_images")), bool(item.get("show_workflow_images"))))
        for number, flags in (item.get("order_visibility") or {}).items():
            if not str(number).strip() or not isinstance(flags, dict):
                raise ValueError("invalid_order_policy")
            cur.execute("""INSERT INTO cloud_share_order_visibility
                (token_hash, order_number, show_order, show_images, show_workflow_images,
                show_logistics) VALUES (?,?,?,?,?,?)""",
                (sid, str(number), bool(flags.get("show_order", True)),
                 flags.get("show_images"), flags.get("show_workflow_images"), flags.get("show_logistics")))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return "restored"


@b2_test_bp.route("/api/order-cloud/sync/cutover/status", methods=["GET"])
def cutover_status():
    err = _authorized()
    if err: return err
    try:
        target = _target()
        ids = _list_ids()
        return jsonify({"ok": True, "result": {"target": target, "single_target": True,
            "archive_share_ids": ids, "scoped_restore_supported": True,
            "independent_of_tidb": True, "restore_enabled": _enabled()}})
    except Exception as exc:
        return jsonify({"ok": False, "error": type(exc).__name__}), 503


@b2_test_bp.route("/api/order-cloud/sync/cutover/identity-status", methods=["GET"])
def cutover_identity_status():
    err = _authorized()
    if err: return err
    try:
        target = _target()
        from services.order_share_signing_keyring import primary_key
        # A stable signing identity is independent of the active TiDB.
        key_ok = primary_key() is not None
        archive_ok = bool(_cipher_key()) and isinstance(_list_ids(), list)
        return jsonify({"ok": True, "result": {"target": target,
            "ready": bool(key_ok and archive_ok and _enabled()),
            "signing_identity_present": key_ok, "archive_readable": archive_ok,
            "restore_enabled": _enabled()}})
    except Exception as exc:
        return jsonify({"ok": False, "error": type(exc).__name__}), 503


@b2_test_bp.route("/api/order-cloud/sync/cutover/archive-share", methods=["POST"])
def cutover_archive_share():
    err = _authorized()
    if err: return err
    if not _enabled():
        return jsonify({"ok": False, "error": "recovery_not_enabled"}), 409
    try:
        body = request.get_json(silent=True) or {}
        _target(body.get("target"))
        return jsonify({"ok": True, "result": _capture(body.get("token"))})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": type(exc).__name__}), 503


@b2_test_bp.route("/api/order-cloud/sync/cutover/restore-shares", methods=["POST"])
def cutover_restore_shares():
    err = _authorized()
    if err: return err
    if not _enabled():
        return jsonify({"ok": False, "error": "recovery_not_enabled"}), 409
    try:
        body = request.get_json(silent=True) or {}
        target = _target(body.get("target"))
        requested = body.get("only_share_ids")
        expected = body.get("expected_share_ids")
        if (not isinstance(requested, list) or not requested or len(requested) > 100
                or len(requested) != len(set(requested)) or not isinstance(expected, list)
                or set(requested) != set(expected)
                or any(not HASH.fullmatch(str(x)) for x in requested)):
            raise ValueError("invalid_scoped_ids")
        archive_ids = set(_list_ids())
        from services.order_share_admin_runtime_patch import _ensure_columns
        _ensure_columns()
        conn = get_db_connection()
        report = {"target": target, "scoped": True, "restored": 0, "existing": 0,
                  "inactive": 0, "conflict": [], "customer_missing": [], "unresolved": []}
        try:
            if str(getattr(conn, "active_target", target)) != target:
                raise ValueError("target_changed")
            for sid in requested:
                if sid not in archive_ids:
                    report["unresolved"].append(sid)
                    continue
                item = _read(sid)
                if item is None:
                    report["unresolved"].append(sid)
                    continue
                outcome = _restore_one(conn, item)
                if outcome in ("restored", "existing"):
                    report[outcome] += 1
                elif outcome == "inactive":
                    report["inactive"] += 1
                    report["unresolved"].append(sid)
                else:
                    report[outcome].append(sid)
        finally:
            conn.close()
        report["complete"] = not any(report[k] for k in ("conflict", "customer_missing", "unresolved"))
        return jsonify({"ok": True, "result": report})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": type(exc).__name__}), 503


@b2_test_bp.after_app_request
def cutover_capture_mutations(response):
    """Best effort encrypted B2 tombstones/policy backups after authorized share edits.

    Disabled without explicit rollout flag; does not change the response or
    grant permissions. A later cutover preflight must check archive coverage.
    """
    if not _enabled() or request.method != "POST" or response.status_code >= 300:
        return response
    path = request.path
    if path not in {
        "/api/order-cloud/share/create",
        "/api/order-cloud/share/update",
        "/api/order-cloud/share/revoke",
        "/api/order-cloud/share/update-by-hash",
        "/api/order-cloud/share/revoke-by-hash",
    }:
        return response
    try:
        data = request.get_json(silent=True) or {}
        token = str(data.get("token") or "")
        if path.endswith("/create"):
            result = (response.get_json(silent=True) or {}).get("result") or {}
            url = str(result.get("share_url") or "")
            token = url.rsplit("/", 1)[-1] if "/share/" in url else ""
        elif path.endswith("-by-hash") and not token:
            sid = str(data.get("token_hash") or data.get("share_id") or "").lower()
            archived = _read(sid) if HASH.fullmatch(sid) else None
            token = str((archived or {}).get("token") or "")
        if token:
            _capture(token)
    except Exception as exc:
        # Do not write raw tokens, user identities, or bearer credentials to logs.
        print("[WARN] ORDER cutover archive update pending: " + type(exc).__name__, flush=True)
    return response
