"""Portable encrypted ORDER share identity/policy backup, independent of B2.

The export is read-only. The restore function is intentionally offline-only,
not a web route, and never merges an older backup into a live share roster.
"""
import base64
import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timezone
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT = "order-share-recovery-1"
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50000
HEX = re.compile(r"[0-9a-f]{64}\Z")
TARGET = re.compile(r"TIDB[1-9][0-9]{0,8}\Z")
TABLES = {
    "cloud_share_tokens": (
        "token_hash", "customer_key", "mode", "status", "source_site",
        "history_scope", "status_filter_mode", "include_cancelled", "created_at",
        "expires_at", "show_pdf_pages", "allow_report_pdf_download", "show_images",
        "show_workflow_images", "access_count", "last_accessed_at",
    ),
    "cloud_share_order_visibility": (
        "token_hash", "order_number", "show_order", "show_images",
        "show_workflow_images", "show_logistics", "updated_at",
    ),
    "cloud_share_link_keys": ("key_id", "signing_key"),
}
FLAGS = {"include_cancelled", "show_pdf_pages", "allow_report_pdf_download",
         "show_images", "show_workflow_images", "show_order", "show_logistics"}


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _scalar(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if value is None or type(value) in (str, int, bool):
        return value
    raise ValueError("unsupported recovery field type")


def _settings():
    key = os.getenv("ORDER_RECOVERY_BUNDLE_KEY", "").strip().lower()
    namespace = os.getenv("ORDER_RECOVERY_NAMESPACE", "").strip()
    if not HEX.fullmatch(key) or len(set(key)) < 8 or not re.fullmatch(r"[A-Za-z0-9_.-]{8,80}", namespace):
        raise ValueError("dedicated recovery key and namespace required")
    return bytes.fromhex(key), namespace


def _read_rows(conn, cursor, row_dict, table, columns):
    cur = cursor(conn)
    cur.execute("SELECT * FROM " + table + " LIMIT " + str(MAX_ROWS + 1))
    # Unknown schema must not silently drop a future permission field.
    actual = {str(item[0]) for item in cur.description}
    if actual != set(columns):
        raise ValueError("recovery schema differs: " + table)
    rows = cur.fetchall()
    if len(rows) > MAX_ROWS:
        raise ValueError("recovery row limit exceeded")
    return [{k: _scalar(row_dict(row, cur)[k]) for k in columns} for row in rows]


def validate_state(state, namespace):
    if not isinstance(state, dict) or state.get("format") != FORMAT or state.get("namespace") != namespace:
        raise ValueError("recovery identity mismatch")
    if not TARGET.fullmatch(str(state.get("source_target") or "")):
        raise ValueError("recovery source target unknown")
    if type(state.get("captured_at")) is not int or state["captured_at"] <= 0:
        raise ValueError("recovery capture time invalid")
    tables = state.get("tables")
    if not isinstance(tables, dict) or set(tables) != set(TABLES):
        raise ValueError("recovery tables incomplete")
    for table, columns in TABLES.items():
        rows = tables[table]
        if not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise ValueError("recovery rows invalid")
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(columns):
                raise ValueError("recovery columns incomplete")
            for k, v in row.items():
                _scalar(v)
                if k in FLAGS and v is not None and (type(v) not in (bool, int) or v not in (0, 1)):
                    raise ValueError("recovery permission invalid")
    shares = tables["cloud_share_tokens"]
    ids = set()
    for row in shares:
        sid = row["token_hash"]
        if not isinstance(sid, str) or not HEX.fullmatch(sid) or sid in ids:
            raise ValueError("recovery share identity invalid")
        if not isinstance(row["customer_key"], str) or not row["customer_key"].strip():
            raise ValueError("recovery customer identity invalid")
        if row["status"] not in ("active", "revoked", "expired"):
            raise ValueError("recovery share status unknown")
        if any(row[k] is None for k in FLAGS.intersection(row)):
            raise ValueError("recovery global permission missing")
        ids.add(sid)
    pairs = set()
    for row in tables["cloud_share_order_visibility"]:
        pair = (row["token_hash"], row["order_number"])
        if pair[0] not in ids or not isinstance(pair[1], str) or not pair[1].strip() or pair in pairs or row["show_order"] is None:
            raise ValueError("recovery order visibility identity invalid")
        pairs.add(pair)
    keys = tables["cloud_share_link_keys"]
    if len(keys) != 1 or keys[0]["key_id"] != 1 or not HEX.fullmatch(str(keys[0]["signing_key"] or "")):
        raise ValueError("original share signing identity missing")
    return state


def seal(state, key, namespace):
    validate_state(state, namespace)
    payload = _canonical(state)
    if len(payload) > MAX_BYTES:
        raise ValueError("recovery bundle too large")
    nonce = os.urandom(12)
    encrypted = nonce + AESGCM(key).encrypt(nonce, payload, FORMAT.encode())
    return {"format": FORMAT, "ciphertext": base64.b64encode(encrypted).decode("ascii"),
            "sha256": hashlib.sha256(encrypted).hexdigest()}


def unseal(bundle, key, namespace):
    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
        raise ValueError("recovery format invalid")
    encoded = bundle.get("ciphertext")
    if not isinstance(encoded, str) or len(encoded) > (MAX_BYTES + 28) * 2:
        raise ValueError("recovery bundle size invalid")
    encrypted = base64.b64decode(encoded, validate=True)
    if len(encrypted) < 29 or len(encrypted) > MAX_BYTES + 28 or hashlib.sha256(encrypted).hexdigest() != bundle.get("sha256"):
        raise ValueError("recovery bundle integrity invalid")
    payload = AESGCM(key).decrypt(encrypted[:12], encrypted[12:], FORMAT.encode())
    return validate_state(json.loads(payload), namespace)


def read_state(conn, cursor, row_dict, namespace, *, now=None):
    target = str(getattr(conn, "active_target", "") or "")
    if not TARGET.fullmatch(target):
        raise ValueError("recovery source target unknown")
    # Require one consistent transaction across tokens, overrides and key.
    conn.rollback()
    cur = cursor(conn)
    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    cur.execute("START TRANSACTION")
    try:
        tables = {table: _read_rows(conn, cursor, row_dict, table, columns)
                  for table, columns in TABLES.items()}
        return validate_state({"format": FORMAT, "namespace": namespace,
                               "source_target": target, "captured_at": int(time.time() if now is None else now),
                               "tables": tables}, namespace)
    finally:
        conn.rollback()


def restore_empty(conn, cursor, row_dict, bundle, key, namespace, *,
                  expected_target, confirmed_sha256, offline_confirmed=False, now=None):
    """Offline operator tool ONLY. All checks precede inserts; rollback on failure."""
    if offline_confirmed is not True or confirmed_sha256 != bundle.get("sha256"):
        raise ValueError("explicit offline recovery confirmation required")
    state = unseal(bundle, key, namespace)
    target = str(getattr(conn, "active_target", "") or "")
    if not TARGET.fullmatch(target) or target != expected_target or target == state["source_target"]:
        raise ValueError("restore requires a different, explicitly selected target")
    age = int(time.time() if now is None else now) - state["captured_at"]
    if not 0 <= age <= 600:
        raise ValueError("backup is stale; no automatic restoration of possibly revoked links")
    try:
        for table, columns in TABLES.items():
            if _read_rows(conn, cursor, row_dict, table, columns):
                raise ValueError("restore destination is not empty: " + table)
        cur = cursor(conn)
        for table in ("cloud_share_tokens", "cloud_share_order_visibility", "cloud_share_link_keys"):
            columns = TABLES[table]
            rows = state["tables"][table]
            if rows:
                cur.executemany("INSERT INTO " + table + " (" + ",".join(columns) + ") VALUES (" +
                                ",".join("?" for _ in columns) + ")",
                                [tuple(row[k] for k in columns) for row in rows])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"target": target, "restored_share_rows": len(state["tables"]["cloud_share_tokens"])}


def policy_digest(state):
    """Stable policy/key proof; exclude access telemetry, not revocations."""
    tables = {}
    for table, rows in state["tables"].items():
        normalized = [
            {k: (int(v) if k in FLAGS and v is not None else v)
             for k, v in row.items() if k not in ("access_count", "last_accessed_at")}
            for row in rows
        ]
        tables[table] = sorted(normalized, key=_canonical)
    return hashlib.sha256(_canonical(tables)).hexdigest()


def active_roster_digest(state):
    """Bind the snapshot to the actual per-link policies consumed by B."""
    flags = ("show_order", "show_images", "show_workflow_images", "show_logistics")
    overrides = {}
    for row in state["tables"]["cloud_share_order_visibility"]:
        overrides.setdefault(row["token_hash"], {})[row["order_number"]] = {
            k: None if row[k] is None else bool(row[k]) for k in flags}
    rows = []
    for row in state["tables"]["cloud_share_tokens"]:
        if row["status"] != "active":
            continue
        expiry = row["expires_at"]
        epoch = 0
        if expiry:
            dt = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            epoch = int(dt.timestamp())
            if epoch <= state["captured_at"]:
                continue
        rows.append({
            "share_id": row["token_hash"], "customer_key": row["customer_key"],
            "expires_at_epoch": epoch, "is_permanent": not bool(expiry),
            "history_scope": str(row["history_scope"] or "current"),
            **{k: bool(row[k]) for k in ("show_images", "show_workflow_images", "show_pdf_pages")},
            "order_visibility": overrides.get(row["token_hash"], {}),
        })
    rows.sort(key=lambda row: row["share_id"])
    return hashlib.sha256(_canonical(rows)).hexdigest(), len(rows)


def recovery_proof(state, *, backup=None, expected_digest=None):
    digest = policy_digest(state)
    if backup is not None:
        if backup["source_target"] == state["source_target"]:
            raise ValueError("recovery backup must originate from a different target")
        if policy_digest(backup) != digest:
            raise ValueError("restored share policy differs from encrypted backup")
    if expected_digest is not None and expected_digest != digest:
        raise ValueError("share policy changed during recovery")
    roster_hash, count = active_roster_digest(state)
    return {"version": 1, "policy_sha256": digest, "active_roster_sha256": roster_hash,
            "active_links": count, "backup_verified": backup is not None}


def export_response():
    """Existing repair authorization + dedicated encryption key, no raw values in response."""
    import hmac
    from flask import jsonify, request
    from blueprints.b2_test_bp import _order_cloud_auth_source
    from services.order_desktop_grant import authorized
    from database import get_db_connection, get_cursor, get_row_dict
    _, error = _order_cloud_auth_source()
    if error:
        return error
    configured = os.getenv("ORDER_SYNC_CHECKPOINT_KEY", "").strip()
    supplied = request.headers.get("X-Order-Checkpoint-Key", "")
    if not (authorized("replicas:verify-repair") or
            (len(configured) >= 24 and hmac.compare_digest(configured, supplied))):
        return jsonify({"ok": False, "error": "recovery authorization required"}), 401
    try:
        key, namespace = _settings()
        from tidb_targets import selected_target, failover_enabled, mirror_enabled, valid_target
        import b2_targets as slots
        if request.content_length is not None and request.content_length > 12 * 1024 * 1024:
            return jsonify({"ok": False, "error": "recovery request too large"}), 413
        raw = request.stream.read(12 * 1024 * 1024 + 1)
        if len(raw) > 12 * 1024 * 1024:
            return jsonify({"ok": False, "error": "recovery request too large"}), 413
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not set(payload).issubset(
            {"expected_target", "expected_backend", "verify_bundle", "expected_policy_sha256", "verify_media", "isolated"}
        ):
            return jsonify({"ok": False, "error": "invalid recovery request"}), 400
        expected = payload.get("expected_target")
        backend = payload.get("expected_backend")
        verify_bundle = payload.get("verify_bundle")
        expected_digest = payload.get("expected_policy_sha256")
        if "verify_bundle" in payload or "expected_policy_sha256" in payload or "verify_media" in payload:
            if (not valid_target(expected) or selected_target() != expected
                    or failover_enabled() or mirror_enabled() or not slots.active_only()
                    or slots.selected_backend() != backend):
                return jsonify({"ok": False, "error": "recovery requires pinned TiDB and B2"}), 409
            slots.config(backend, required=True)
            if sum(k in payload for k in ("verify_bundle", "expected_policy_sha256", "verify_media")) != 1:
                return jsonify({"ok": False, "error": "invalid recovery proof mode"}), 400
            if "verify_bundle" in payload and not isinstance(verify_bundle, dict):
                return jsonify({"ok": False, "error": "invalid recovery bundle"}), 400
            if "expected_policy_sha256" in payload and not HEX.fullmatch(str(expected_digest or "")):
                return jsonify({"ok": False, "error": "invalid recovery policy digest"}), 400
        if payload.get("isolated") is True or "verify_media" in payload:
            from services.order_recovery_isolation import isolation_proof, verify_media
            try:
                isolation = isolation_proof(expected, backend)
            except ValueError:
                return jsonify({"ok": False, "error": "recovery isolation not configured"}), 409
            if "verify_media" in payload:
                try:
                    result = verify_media(expected, backend, payload["verify_media"])
                    return jsonify({"ok": True, "result": result}), 200, {"Cache-Control": "private, no-store"}
                except Exception as exc:
                    print("[ORDER] isolated media verification unavailable:", type(exc).__name__)
                    return jsonify({"ok": False, "error": "recovery media unconfirmed"}), 503
        else:
            isolation = None
        try:
            backup = unseal(verify_bundle, key, namespace) if verify_bundle is not None else None
        except Exception:
            return jsonify({"ok": False, "error": "recovery backup unconfirmed"}), 409
        conn = get_db_connection()
        try:
            state = read_state(conn, get_cursor, get_row_dict, namespace)
        finally:
            conn.close()
        if expected and state["source_target"] != expected:
            return jsonify({"ok": False, "error": "recovery target changed"}), 409
        try:
            proof = recovery_proof(state, backup=backup, expected_digest=expected_digest)
        except Exception:
            return jsonify({"ok": False, "error": "recovery policy unconfirmed"}), 409
        proof.update(target=state["source_target"], backend=slots.selected_backend(),
                     active_only=slots.active_only(),
                     pinned=not failover_enabled() and not mirror_enabled())
        if isolation is not None:
            proof["isolation"] = isolation
        result = {"source_target": state["source_target"], "captured_at": state["captured_at"],
                  "share_rows": len(state["tables"]["cloud_share_tokens"]),
                  "visibility_rows": len(state["tables"]["cloud_share_order_visibility"]),
                  "proof": proof}
        if expected_digest is None:
            result["bundle"] = seal(state, key, namespace)
        response = jsonify({"ok": True, "result": result})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:
        # Avoid logging DB values, key, ciphertext or bearer credentials.
        print("[ORDER] recovery export unavailable:", type(exc).__name__)
        return jsonify({"ok": False, "error": "recovery export unavailable"}), 503
