"""Explicit G-stage acceptance checks. Read only; no inactive slot or repair fallback."""
import os
import re
import time
import hashlib
import json


def isolation_proof(target, backend):
    from tidb_targets import selected_target, failover_enabled, mirror_enabled, target_settings
    import b2_targets as slots
    if (str(os.getenv("ORDER_RECOVERY_ISOLATED", "")).strip().lower() not in ("1", "true", "yes", "on")
            or target != selected_target() or target == "AUTO" or failover_enabled() or mirror_enabled()
            or not slots.active_only() or slots.operation_backends() != (backend,)):
        raise ValueError("explicit isolated recovery configuration required")
    # Only the selected slot may have credentials/configured endpoints in the
    # dedicated acceptance service. Never echo their values.
    tidb_fields = {"URL", "HOST", "PORT", "USER", "PASSWORD", "NAME"}
    b2_fields = {"KEY_ID", "APPLICATION_KEY", "BUCKET_NAME", "ENDPOINT"}
    allowed_db = {target + "_" + field for field in tidb_fields}
    if target == "TIDB1":
        allowed_db |= {"DATABASE_URL", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME",
                       "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"}
    prefixes = ("B2",) if backend == slots.PRIMARY else (("B2_SECONDARY", "B2_2") if backend == slots.SECONDARY else (backend.upper(),))
    allowed_b2 = {prefix + "_" + field for prefix in prefixes for field in b2_fields}
    legacy_db = {"DATABASE_URL", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME",
                 "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"}
    for name, value in os.environ.items():
        if not str(value or "").strip():
            continue
        if ((name in legacy_db or re.fullmatch(r"TIDB[1-9][0-9]*_(URL|HOST|PORT|USER|PASSWORD|NAME)", name)) and name not in allowed_db):
            raise ValueError("inactive database settings present")
        if re.fullmatch(r"B2(?:_SECONDARY|_[1-9][0-9]*)?_(KEY_ID|APPLICATION_KEY|BUCKET_NAME|ENDPOINT)", name) and name not in allowed_b2:
            raise ValueError("inactive storage settings present")
    if str(os.getenv("ORDER_CDN_BASE_URL") or "").strip():
        raise ValueError("disable legacy CDN for isolated acceptance")
    db = target_settings(target)
    cfg = slots.config(backend, required=True)
    if not db["configured"]:
        raise ValueError("selected database not configured")
    # Identifies the configured physical endpoint/database/bucket without credentials.
    identity = hashlib.sha256(json.dumps([db["host"],db["port"],db["database"],cfg["endpoint"],cfg["bucket_name"]],
                                         separators=(",",":")).encode()).hexdigest()
    return {"version": 1, "inactive_settings_absent": True, "connection_guard": True,
            "route_sha256": identity}


def media_identity(row):
    fields = ("asset_key","sha256","object_key","storage_backend","file_size",
              "thumb_object_key","thumb_sha256","thumb_file_size","content_type")
    return {k: row.get(k) for k in fields}


def _read_byte(client, bucket, key, size):
    if not isinstance(key, str) or not key or type(size) is not int or size <= 0:
        raise ValueError("missing object evidence")
    obj = client.get_object(Bucket=bucket, Key=key, Range="bytes=0-0")
    body = obj.get("Body")
    try:
        if (obj.get("ResponseMetadata", {}).get("HTTPStatusCode") != 206
                or obj.get("ContentRange") != f"bytes 0-0/{size}"
                or body is None or len(body.read(2)) != 1):
            raise ValueError("physical object size/read evidence mismatch")
    finally:
        if body is not None:
            body.close()


def verify_media(target, backend, wanted):
    proof = isolation_proof(target, backend)
    if (not isinstance(wanted, list) or not 1 <= len(wanted) <= 4
            or any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) for key in wanted)
            or len(set(wanted)) != len(wanted)):
        raise ValueError("invalid recovery asset identities")
    from database import get_db_connection, get_cursor, get_row_dict
    from services.order_cloud_asset_service import _backend_client
    conn = get_db_connection()
    try:
        if getattr(conn, "active_target", "") != target:
            raise ValueError("recovery target changed")
        cur = get_cursor(conn)
        cur.execute("SELECT asset_key,sha256,object_key,storage_backend,file_size,"
                    "thumb_object_key,thumb_sha256,thumb_file_size,content_type "
                    "FROM cloud_assets WHERE active=TRUE AND customer_visible=TRUE AND asset_key IN ("
                    + ",".join("?" for _ in wanted) + ")", tuple(wanted))
        rows = {row["asset_key"]: row for row in (get_row_dict(raw,cur) for raw in cur.fetchall())}
    finally:
        conn.close()
    if set(rows) != set(wanted) or any(row["storage_backend"] != backend for row in rows.values()):
        raise ValueError("missing or inactive media identity")
    client,cfg = _backend_client(backend)
    start = time.monotonic()
    objects = {}
    for row in rows.values():
        if not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sha256") or "")):
            raise ValueError("invalid indexed media SHA")
        pairs = [(row["object_key"],row["file_size"])]
        if str(row.get("content_type") or "").lower().startswith("image/"):
            if not re.fullmatch(r"[0-9a-f]{64}",str(row.get("thumb_sha256") or "")):
                raise ValueError("thumbnail metadata missing")
            pairs.append((row["thumb_object_key"],row["thumb_file_size"]))
        for key,size in pairs:
            if key in objects:
                if objects[key] != size:
                    raise ValueError("conflicting object size")
                continue
            if time.monotonic()-start > 10:
                raise TimeoutError("media batch budget exhausted")
            _read_byte(client,cfg["bucket_name"],key,size)
            objects[key]=size
    return {"version":1,"target":target,"backend":backend,"isolation":proof,
            "assets":[media_identity(rows[key]) for key in wanted],"objects_read":len(objects)}
