"""Stable public-link signing identity, with authenticated historical keys.

The Render master secret is independent of TiDB/B2. Historical database keys
are accepted ONLY after HMAC verification. The live share row still decides
authorization, expiry, visibility, and revocation. Never restore a policy here.
A controlled migration copies immutable encrypted key objects to private B2;
normal operation reads only allowed slots and never writes keys.
"""
import hashlib
import hmac
import json
import os
import re
import threading
import time

PREFIX = "order-cloud/share-directory/v1/signing-keys/"
_HEX = re.compile(r"[a-f0-9]{64}\Z")
_LIMIT = 32
_MAX_OBJECT = 1024
_LOCK = threading.RLock()
_KEYS = frozenset()
_LOADED = False
_RETRY_AT = 0.0


def _after_fork():
    # Gunicorn preload may fork while a daemon startup probe owns the lock.
    # The worker retains completed immutable keys but never an orphaned lock.
    global _LOCK, _RETRY_AT
    _LOCK = threading.RLock()
    if not _LOADED:
        _RETRY_AT = 0.0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def primary_key():
    secret = (os.getenv("AUTOMATION_MASTER_KEY") or "").strip().encode()
    if not secret:
        return None
    return hmac.new(secret, b"order-share-public-link-primary:v2", hashlib.sha256).digest()


def _migration_enabled():
    return (os.getenv("ORDER_SHARE_KEY_MIGRATION") == "1"
            and str(os.getenv("ORDER_RECOVERY_ISOLATED") or "").lower() not in
            ("1", "true", "yes", "on"))


def _valid_key(value):
    return isinstance(value, str) and bool(_HEX.fullmatch(value))


def _object_name(key):
    return PREFIX + hashlib.sha256(bytes.fromhex(key)).hexdigest() + ".enc"


def _cipher():
    from services.order_share_directory_b2 import cipher, master_key
    return cipher(b"order-share-signing-keyring:v1\x00" + master_key())


def _decode_object(client, bucket, name):
    obj = client.get_object(Bucket=bucket, Key=name)
    body = obj["Body"]
    try:
        data = body.read(_MAX_OBJECT + 1)
    finally:
        body.close()
    if len(data) > _MAX_OBJECT:
        raise ValueError("key object too large")
    value = json.loads(_cipher().decrypt(data))
    key = value.get("key")
    if value.get("version") != 1 or not _valid_key(key) or _object_name(key) != name:
        raise ValueError("invalid key object")
    return key


def _read_bucket(client, bucket):
    page = client.list_objects_v2(Bucket=bucket, Prefix=PREFIX, MaxKeys=_LIMIT + 1)
    if page.get("IsTruncated") or len(page.get("Contents") or []) > _LIMIT:
        raise ValueError("keyring limit exceeded")
    keys = set()
    for item in page.get("Contents") or []:
        name = item.get("Key", "")
        if not re.fullmatch(re.escape(PREFIX) + r"[a-f0-9]{64}\.enc", name):
            raise ValueError("unexpected keyring object")
        keys.add(_decode_object(client, bucket, name))
    return keys


def _copy_keys(client, bucket, existing, keys):
    missing = set(keys) - set(existing)
    if not missing:
        return
    grants = client.get_bucket_acl(Bucket=bucket)["Grants"]
    if not grants or not all(g.get("Grantee", {}).get("Type") == "CanonicalUser" for g in grants):
        raise ValueError("keyring bucket privacy unconfirmed")
    for key in sorted(missing):
        name = _object_name(key)
        data = _cipher().encrypt(json.dumps({"version":1,"key":key}).encode())
        client.put_object(Bucket=bucket, Key=name, Body=data, ContentType="application/octet-stream")
        if not hmac.compare_digest(_decode_object(client, bucket, name), key):
            raise ValueError("keyring readback mismatch")


def _read_db(conn):
    from database import get_cursor, get_row_dict
    try:
        cur = get_cursor(conn)
        try:
            cur.execute("SELECT signing_key FROM cloud_share_link_keys WHERE key_id=1")
            row = cur.fetchone()
        except Exception as exc:
            if getattr(exc, "args", ()) and exc.args[0] == 1146:
                return None
            raise
        value = (get_row_dict(row, cur) or {}).get("signing_key") if row else None
        if value is not None and not _valid_key(value):
            raise ValueError("invalid historical key")
        return value
    finally:
        conn.close()


def _collect(previous):
    from database import get_db_connection, get_db_connection_for_target
    from tidb_targets import target_configured
    from services.order_share_directory_b2 import _bot_stores, read_registry, master_key
    migrate = _migration_enabled()
    keys = set(previous)
    db_ok, db_failed, b2_ok, b2_failed = [], [], [], []
    selected = None
    try:
        conn = get_db_connection()
        selected = str(getattr(conn, "active_target", "") or "")
        key = _read_db(conn)
        if key:
            keys.add(key)
        db_ok.append(selected or "selected")
    except Exception:
        db_failed.append(selected or "selected")
    if migrate:
        # Explicit maintenance only. Do not connect inactive slots during G
        # isolated recovery; get_db_connection_for_target also enforces it.
        for target in ("TIDB1", "TIDB2"):
            if target == selected and target in db_ok:
                continue
            if not target_configured(target):
                continue
            try:
                key = _read_db(get_db_connection_for_target(target))
                if key:
                    keys.add(key)
                db_ok.append(target)
            except Exception:
                db_failed.append(target)
    stores = []
    for name, client, bucket, error in _bot_stores():
        if error:
            b2_failed.append(name)
            continue
        try:
            existing = _read_bucket(client, bucket)
            keys.update(existing)
            # Existing encrypted directory may contain an older signing key.
            # It is NEVER used as a source of live share authorization.
            if migrate:
                try:
                    registry = read_registry(client, bucket, master_key())
                    if registry:
                        keys.update([registry["primary_key"], *registry["legacy_keys"]])
                except Exception:
                    # Existing directory and immutable keyring are independent.
                    b2_failed.append(name + ":directory")
            stores.append((name, client, bucket, existing))
            b2_ok.append(name)
        except Exception:
            b2_failed.append(name)
    if len(keys) > _LIMIT or not all(_valid_key(k) for k in keys):
        raise ValueError("invalid historical key set")
    if migrate:
        # Content-addressed immutable entries: two processes adding different
        # keys cannot overwrite each other's history.
        for name, client, bucket, existing in stores:
            try:
                _copy_keys(client, bucket, existing, keys)
            except Exception:
                b2_failed.append(name + ":copy")
    print("[ORDER-SHARE-KEYRING] " + json.dumps({
        "historical_keys":len(keys), "migration":migrate,
        "db_ok":db_ok,"db_failed":db_failed,"b2_ok":b2_ok,"b2_failed":b2_failed
    }), flush=True)
    return frozenset(keys), not (db_failed or b2_failed) and bool(keys)


def legacy_keys():
    """Load once, retry only after partial failure and with a 5-minute throttle."""
    global _KEYS, _LOADED, _RETRY_AT
    if _LOADED or time.monotonic() < _RETRY_AT:
        return tuple(bytes.fromhex(k) for k in _KEYS)
    with _LOCK:
        if _LOADED or time.monotonic() < _RETRY_AT:
            return tuple(bytes.fromhex(k) for k in _KEYS)
        # Keep the retry gate open while the initial load is in progress.
        # Concurrent requests must wait for the lock rather than see an empty
        # key set and incorrectly return 404 during a valid migration.
        try:
            _KEYS, _LOADED = _collect(_KEYS)
        except Exception as exc:
            print("[ORDER-SHARE-KEYRING] unavailable " + type(exc).__name__, flush=True)
        finally:
            _RETRY_AT = time.monotonic() + 300
        return tuple(bytes.fromhex(k) for k in _KEYS)

def schedule_migration_probe(app):
    """Explicitly requested one-shot migration + live route check, no tokens in logs."""
    if not _migration_enabled():
        return
    samples = [v.strip() for v in os.getenv("ORDER_SHARE_KEY_PROBE", "").split(",") if v.strip()]
    samples = [v for v in samples if re.fullmatch(r"m1_[0-9a-f]{64}_[A-Za-z0-9_-]{43}", v)][:4]
    def run():
        time.sleep(5)
        try:
            legacy_keys()
            from services.order_share_links import share_token_hash
            with app.test_client() as client:
                for index, token in enumerate(samples, 1):
                    verified = hmac.compare_digest(share_token_hash(token), token[3:67])
                    response = client.get("/share/" + token, base_url="https://flask-393d.onrender.com")
                    print("[ORDER-SHARE-KEY-PROBE] " + json.dumps({
                        "sample":index,"signature_valid":verified,"page":response.status_code
                    }), flush=True)
        except Exception as exc:
            print("[ORDER-SHARE-KEY-PROBE] failed " + type(exc).__name__, flush=True)
    threading.Thread(target=run, daemon=True, name="order-share-key-migration").start()
