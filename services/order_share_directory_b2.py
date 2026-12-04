"""Independent encrypted ORDER directory: bootstrap foundation, NOT active authorization."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

OBJECT = "order-cloud/share-directory/v1/registry.enc"
MAX_BYTES = 4 * 1024 * 1024
TARGETS = ("TIDB1", "TIDB2")
HEX = re.compile(r"[0-9a-f]{64}\Z")


class DirectoryError(RuntimeError):
    """Fixed safe diagnostic codes only."""


def require(condition, code):
    if not condition:
        raise DirectoryError(code)


def master_key():
    key = (os.environ.get("AUTOMATION_MASTER_KEY") or "").strip().encode()
    require(bool(key), "master_key_missing")
    return key


def cipher(key, legacy=False):
    require(isinstance(key, bytes) and bool(key), "master_key_missing")
    prefix = b"" if legacy else b"order-share-directory:v1\x00"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(prefix + key).digest()))


def epoch(value):
    if value is None:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        raise DirectoryError("invalid_timestamp") from None


def normalize_share(row):
    identity = str(row.get("token_hash") or "")
    require(bool(HEX.fullmatch(identity)), "invalid_share_identity")
    status = str(row.get("status") or "").lower()
    require(status in ("active", "revoked"), "unknown_share_status")
    key = str(row.get("customer_key") or "")
    require(bool(key) and row.get("customer_active") in (0, 1), "customer_missing")
    return {"token_hash": identity, "customer_key": key,
            "customer_name": str(row.get("customer_name") or key),
            "customer_active": bool(row["customer_active"]), "status": status,
            "created_at": epoch(row.get("created_at")), "expires_at": epoch(row.get("expires_at"))}


def normalize_bot(row, key):
    require(row.get("plugin_key") == "ORDER_SHARES", "invalid_bot_plugin")
    identity = str(row.get("bot_key") or "")
    require(bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,62}[a-z0-9]", identity)), "invalid_bot_key")
    require(row.get("enabled") in (0, 1), "invalid_bot_status")
    try:
        token = cipher(key, legacy=True).decrypt(
            str(row.get("token_encrypted") or "").encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError, TypeError):
        raise DirectoryError("bot_decrypt_failed") from None
    webhook = str(row.get("webhook_secret") or "")
    require(bool(token and webhook), "bot_credentials_missing")
    return {"bot_key": identity, "bot_username": str(row.get("bot_username") or ""),
            "plugin_key": "ORDER_SHARES", "enabled": bool(row["enabled"]),
            "token": token, "webhook_secret": webhook}


def index(rows, field):
    result = {}
    for row in rows:
        require(row[field] not in result, "duplicate_identity")
        result[row[field]] = row
    return result


def build_registry(snapshots, preferred, key, now=None):
    """Never choose an active share over a revoked or unknown one."""
    require(preferred in TARGETS and set(snapshots) == set(TARGETS), "both_targets_required")
    shares, keys, bots = {}, {}, {}
    for target in TARGETS:
        snapshot = snapshots[target]
        shares[target] = index([normalize_share(r) for r in snapshot["shares"]], "token_hash")
        signing = snapshot.get("signing_key")
        if signing is not None:
            require(isinstance(signing, str) and bool(HEX.fullmatch(signing)), "invalid_signing_key")
            keys[target] = signing
        bots[target] = index([normalize_bot(r, key) for r in snapshot["bots"]], "bot_key")
    require(shares["TIDB1"] == shares["TIDB2"], "share_catalog_conflict")
    require(bool(keys), "no_existing_signing_key")
    if bots["TIDB1"] and bots["TIDB2"]:
        require(bots["TIDB1"] == bots["TIDB2"], "bot_configuration_conflict")
    available = bots["TIDB1"] or bots["TIDB2"]
    require(len(available) == 1, "order_bot_not_unique")
    bot = next(iter(available.values()))
    require(bot["enabled"], "order_bot_disabled")
    primary = keys.get(preferred) or next(iter(keys.values()))
    return {"version": 1, "generated_at": int(now if now is not None else datetime.now(timezone.utc).timestamp()),
            "preferred": preferred, "primary_key": primary,
            "legacy_keys": sorted(set(keys.values()) - {primary}),
            "shares": sorted(shares[preferred].values(), key=lambda r: r["token_hash"]),
            "bot": bot, "key_targets": sorted(keys),
            "bot_targets": sorted(t for t in TARGETS if bots[t])}


def validate(registry):
    require(isinstance(registry, dict) and registry.get("version") == 1
            and registry.get("preferred") in TARGETS and type(registry.get("generated_at")) is int,
            "invalid_registry_metadata")
    primary, legacy = registry.get("primary_key"), registry.get("legacy_keys")
    require(isinstance(primary, str) and bool(HEX.fullmatch(primary))
            and isinstance(legacy, list) and len(legacy) <= 1
            and all(isinstance(k, str) and HEX.fullmatch(k) for k in legacy), "invalid_registry_keys")
    shares, bot = registry.get("shares"), registry.get("bot")
    require(isinstance(shares, list) and len(shares) <= 50000 and isinstance(bot, dict), "invalid_registry_structure")
    seen = set()
    for row in shares:
        require(isinstance(row, dict) and isinstance(row.get("token_hash"), str)
                and bool(HEX.fullmatch(row["token_hash"])) and row["token_hash"] not in seen
                and row.get("status") in ("active", "revoked") and type(row.get("customer_active")) is bool
                and isinstance(row.get("customer_key"), str) and isinstance(row.get("customer_name"), str)
                and (row.get("created_at") is None or type(row["created_at"]) is int)
                and (row.get("expires_at") is None or type(row["expires_at"]) is int), "invalid_registry_share")
        seen.add(row["token_hash"])
    require(bot.get("plugin_key") == "ORDER_SHARES" and bot.get("enabled") is True
            and all(isinstance(bot.get(k), str) and bot[k] for k in ("bot_key", "token", "webhook_secret")),
            "invalid_registry_bot")
    return registry


def seal(registry, key):
    data = json.dumps(validate(registry), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    encrypted = cipher(key).encrypt(data)
    require(len(encrypted) <= MAX_BYTES, "registry_too_large")
    return encrypted


def unseal(data, key):
    require(isinstance(data, bytes) and len(data) <= MAX_BYTES, "registry_too_large")
    try:
        return validate(json.loads(cipher(key).decrypt(data)))
    except (InvalidToken, ValueError, UnicodeError, TypeError):
        raise DirectoryError("registry_decrypt_failed") from None


def signature(identity, key):
    digest = hmac.new(bytes.fromhex(key), ("order-share-directory:v1:" + identity).encode("ascii"),
                      hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def signed_token(registry, identity):
    require(isinstance(identity, str) and bool(HEX.fullmatch(identity)), "invalid_share_identity")
    return "m1_" + identity + "_" + signature(identity, registry["primary_key"])


def verifies_existing_token(registry, token):
    match = re.fullmatch(r"m1_([0-9a-f]{64})_([A-Za-z0-9_-]{43})", str(token or ""))
    if not match:
        return False
    identity, supplied = match.groups()
    return any(hmac.compare_digest(supplied, signature(identity, key))
               for key in [registry["primary_key"], *registry["legacy_keys"]])


def active_rows(registry, now):
    """Offline diagnostic only. Not a public-share authorization decision."""
    return [r for r in registry["shares"] if r["status"] == "active" and r["customer_active"]
            and (r["expires_at"] is None or r["expires_at"] > now)]


def read_registry(client, bucket, key):
    try:
        obj = client.get_object(Bucket=bucket, Key=OBJECT)
    except Exception as exc:
        response = getattr(exc, "response", {}) or {}
        if (response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
                and response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")):
            return None
        raise DirectoryError("registry_read_failed") from None
    body = obj["Body"]
    try:
        data = body.read(MAX_BYTES + 1)
    finally:
        body.close()
    return unseal(data, key)


def initialize_registry(client, bucket, registry, key, *, exclusive_maintenance=False):
    """One-time bootstrap, never a routine update primitive or distributed lock."""
    require(exclusive_maintenance is True, "exclusive_maintenance_required")
    try:
        grants = client.get_bucket_acl(Bucket=bucket)["Grants"]
    except Exception:
        raise DirectoryError("bucket_acl_unconfirmed") from None
    require(isinstance(grants, list) and bool(grants)
            and all(g.get("Grantee", {}).get("Type") == "CanonicalUser" for g in grants),
            "bucket_not_confirmed_private")
    require(read_registry(client, bucket, key) is None, "registry_already_exists")
    try:
        client.put_object(Bucket=bucket, Key=OBJECT, Body=seal(registry, key),
                          ContentType="application/octet-stream")
    except DirectoryError:
        raise
    except Exception:
        raise DirectoryError("registry_write_failed") from None
    require(read_registry(client, bucket, key) == registry, "registry_readback_mismatch")


def read_target(target):
    """Exact-target read only. Missing table is not equivalent to a network error."""
    from database import get_db_connection_for_target, get_cursor, get_row_dict
    require(target in TARGETS, "invalid_target")
    conn = get_db_connection_for_target(target)
    try:
        cur = get_cursor(conn)
        cur.execute("""SELECT s.token_hash, s.customer_key, c.customer_name,
                       c.active AS customer_active, s.status, s.created_at, s.expires_at
                       FROM cloud_share_tokens s LEFT JOIN cloud_customers c
                       ON c.customer_key=s.customer_key LIMIT 50001""")
        shares = [get_row_dict(r, cur) for r in cur.fetchall()]
        require(len(shares) <= 50000, "share_catalog_too_large")
        try:
            cur.execute("SELECT signing_key FROM cloud_share_link_keys WHERE key_id=1")
            row = cur.fetchone()
            signing = (get_row_dict(row, cur) or {}).get("signing_key") if row else None
        except Exception as exc:
            if not getattr(exc, "args", ()) or exc.args[0] != 1146:
                raise
            signing = None
        try:
            cur.execute("""SELECT bot_key, bot_username, plugin_key, enabled, token_encrypted, webhook_secret
                           FROM automation_telegram_bots WHERE plugin_key=? LIMIT 3""", ("ORDER_SHARES",))
            bots = [get_row_dict(r, cur) for r in cur.fetchall()]
        except Exception as exc:
            if not getattr(exc, "args", ()) or exc.args[0] != 1146:
                raise
            bots = []
        return {"shares": shares, "signing_key": signing, "bots": bots}
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()


def collect_registry():
    from tidb_targets import preferred_target, target_configured
    require(all(target_configured(t) for t in TARGETS), "both_targets_required")
    snapshots = {}
    for target in TARGETS:
        try:
            snapshots[target] = read_target(target)
        except DirectoryError:
            raise
        except Exception:
            raise DirectoryError(target.lower() + "_read_failed") from None
    return build_registry(snapshots, preferred_target(), master_key())


def safe_summary(registry):
    return {"preferred": registry["preferred"], "shares": len(registry["shares"]),
            "active_shares": len(active_rows(registry, int(datetime.now(timezone.utc).timestamp()))),
            "signing_key_targets": registry["key_targets"], "different_signing_keys": bool(registry["legacy_keys"]),
            "bot_targets": registry["bot_targets"]}


def preflight_report():
    """Read-only, aggregate-only production check. Does not initialize or publish."""
    from tidb_targets import preferred_target, target_configured
    result = {"ready": False, "targets": {}, "b2": "not_checked",
              "catalog": "not_checked", "signing_keys_differ": None,
              "master_key_configured": bool((os.environ.get("AUTOMATION_MASTER_KEY") or "").strip())}
    snapshots = {}
    for target in TARGETS:
        try:
            if not target_configured(target):
                result["targets"][target] = {"state": "not_configured"}
                continue
            s = read_target(target)
            snapshots[target] = s
            result["targets"][target] = {
                "state": "read_ok", "shares": len(s["shares"]),
                "active": sum(str(r.get("status") or "").lower() == "active" for r in s["shares"]),
                "signing_key_present": bool(s.get("signing_key")),
                "order_bot_rows": len(s["bots"]),
                "enabled_order_bots": sum(r.get("enabled") == 1 for r in s["bots"]),
            }
        except Exception:
            result["targets"][target] = {"state": "read_failed"}
    if set(snapshots) == set(TARGETS):
        a, b = (snapshots[t].get("signing_key") for t in TARGETS)
        if a and b:
            result["signing_keys_differ"] = not hmac.compare_digest(str(a), str(b))
        try:
            one, two = (index([normalize_share(r) for r in snapshots[t]["shares"]], "token_hash") for t in TARGETS)
            result["share_comparison"] = {
                "only_tidb1": len(one.keys() - two.keys()),
                "only_tidb2": len(two.keys() - one.keys()),
                "different": sum(one[k] != two[k] for k in one.keys() & two.keys()),
            }
            registry = build_registry(snapshots, preferred_target(), master_key())
            result["catalog"] = "compatible"
            result["summary"] = safe_summary(registry)
        except DirectoryError as exc:
            result["catalog"] = str(exc)
        except Exception:
            result["catalog"] = "validation_failed"
    try:
        from services.order_cloud_asset_service import _backend_client
        client, cfg = _backend_client("b2_primary")
        bucket = cfg["bucket_name"]
        grants = client.get_bucket_acl(Bucket=bucket)["Grants"]
        if not (isinstance(grants, list) and grants and
                all(g.get("Grantee", {}).get("Type") == "CanonicalUser" for g in grants)):
            result["b2"] = "bucket_not_confirmed_private"
        else:
            existing = read_registry(client, bucket, master_key())
            result["b2"] = "registry_exists" if existing is not None else "private_ready_for_initialization"
    except DirectoryError as exc:
        result["b2"] = str(exc)
    except Exception:
        result["b2"] = "read_or_acl_failed"
    result["ready"] = (result["catalog"] == "compatible"
                       and result["b2"] == "private_ready_for_initialization")
    return result


# The Telegram registration is independently recoverable from the full share
# policy bundle. Never publish a partial share catalogue as authorization.
BOT_OBJECT = "order-cloud/share-directory/v1/order-bot.enc"
BOT_FIELDS = ("bot_key", "display_name", "plugin_key", "bot_username",
              "token_encrypted", "token_last4", "webhook_secret", "enabled",
              "is_default", "created_at", "updated_at")
BOT_USERNAME = "xingwangorderlinkbot"
BOT_LIMIT = 64 * 1024


def bot_backup_enabled():
    return os.getenv("ORDER_SHARE_BOT_B2_ENABLED", "").strip().lower() in ("1", "true", "yes", "on", "seed")


def bot_backup_seed_mode():
    return os.getenv("ORDER_SHARE_BOT_B2_ENABLED", "").strip().lower() == "seed"


def _bot_record(row):
    """Validate encrypted registration, including a disabled bot; no raw secrets in logs."""
    require(isinstance(row, dict) and set(row) == set(BOT_FIELDS), "bot_backup_invalid_fields")
    require(row["plugin_key"] == "ORDER_SHARES" and
            str(row["bot_username"] or "").lower() == BOT_USERNAME, "bot_backup_invalid_identity")
    require(bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,62}[a-z0-9]", str(row["bot_key"] or ""))),
            "bot_backup_invalid_key")
    require(row["enabled"] in (0, 1) and row["is_default"] in (0, 1), "bot_backup_invalid_status")
    require(all(isinstance(row[k], str) and row[k] for k in
                ("display_name", "token_encrypted", "webhook_secret", "created_at", "updated_at")),
            "bot_backup_invalid_registration")
    try:
        token = cipher(master_key(), legacy=True).decrypt(row["token_encrypted"].encode("ascii")).decode()
    except Exception:
        raise DirectoryError("bot_backup_token_invalid") from None
    require(bool(token) and row["token_last4"] == token[-4:], "bot_backup_token_invalid")
    return dict(row)


def _bot_semantic(row):
    # Test timestamps and re-encryption randomness are not configuration edits.
    result = {k: row[k] for k in BOT_FIELDS if k not in ("updated_at", "created_at", "token_encrypted")}
    result["token"] = cipher(master_key(), legacy=True).decrypt(row["token_encrypted"].encode("ascii"))
    return result


def _same_bot(a, b):
    return a is not None and b is not None and _bot_semantic(a) == _bot_semantic(b)


def _bot_cipher():
    return cipher(b"order-bot-backup:v1\x00" + master_key())


def _bot_read(client, bucket):
    try:
        obj = client.get_object(Bucket=bucket, Key=BOT_OBJECT)
    except Exception as exc:
        info = getattr(exc, "response", {}) or {}
        if (info.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
                and info.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")):
            return None
        raise DirectoryError("bot_backup_read_failed") from None
    body = obj["Body"]
    try:
        raw = body.read(BOT_LIMIT + 1)
    finally:
        body.close()
    require(len(raw) <= BOT_LIMIT, "bot_backup_size")
    try:
        data = json.loads(_bot_cipher().decrypt(raw))
        require(data.get("version") == 1, "bot_backup_version")
        return _bot_record(data["registration"])
    except DirectoryError:
        raise
    except Exception:
        raise DirectoryError("bot_backup_decrypt_failed") from None


def _bot_write(client, bucket, row):
    # Same private-bucket requirement as the original directory bootstrap.
    try:
        grants = client.get_bucket_acl(Bucket=bucket)["Grants"]
        require(isinstance(grants, list) and bool(grants) and
                all(g.get("Grantee", {}).get("Type") == "CanonicalUser" for g in grants),
                "bot_backup_bucket_not_private")
        payload = json.dumps({"version": 1, "registration": _bot_record(row)},
                             sort_keys=True, separators=(",", ":")).encode()
        encrypted = _bot_cipher().encrypt(payload)
        require(len(encrypted) <= BOT_LIMIT, "bot_backup_size")
        client.put_object(Bucket=bucket, Key=BOT_OBJECT, Body=encrypted,
                          ContentType="application/octet-stream")
        require(_same_bot(_bot_read(client, bucket), row), "bot_backup_readback_mismatch")
    except DirectoryError:
        raise
    except Exception:
        raise DirectoryError("bot_backup_write_failed") from None


def _bot_stores():
    """Reuse canonical slot routing; never touch inactive slots in isolated mode."""
    import b2_targets as slots
    from services.order_cloud_asset_service import _backend_client
    for name in slots.operation_backends():
        if not slots.config(name).get("configured"):
            continue
        try:
            client, cfg = _backend_client(name)
            yield name, client, cfg["bucket_name"], None
        except Exception:
            yield name, None, None, "bot_backup_backend_unavailable"


def _bot_snapshot():
    stores, failures = [], []
    for name, client, bucket, error in _bot_stores():
        if error:
            failures.append(name)
            continue
        try:
            stores.append((name, client, bucket, _bot_read(client, bucket)))
        except Exception:
            failures.append(name)
    require(bool(stores), "bot_backup_no_readable_backend")
    rows = [s[3] for s in stores if s[3] is not None]
    require(not rows or all(_same_bot(rows[0], r) for r in rows), "bot_backup_replica_conflict")
    return stores, failures, rows[0] if rows else None


def read_order_bot_registration(conn):
    from database import get_cursor
    cur = get_cursor(conn)
    cur.execute("SELECT " + ", ".join(BOT_FIELDS) +
                " FROM automation_telegram_bots WHERE plugin_key=? AND LOWER(bot_username)=? LIMIT 2",
                ("ORDER_SHARES", BOT_USERNAME))
    rows = cur.fetchall() or []
    require(len(rows) <= 1, "bot_backup_registration_ambiguous")
    return _bot_record(dict(rows[0])) if rows else None


def _project_bot(conn, row, previous):
    from database import get_cursor
    cur = get_cursor(conn)
    if previous is not None:
        require(previous["bot_key"] == row["bot_key"], "bot_backup_registration_conflict")
        fields = tuple(k for k in BOT_FIELDS if k not in ("bot_key", "created_at"))
        cur.execute("UPDATE automation_telegram_bots SET " +
                    ", ".join(k + "=?" for k in fields) + " WHERE bot_key=? AND plugin_key=?",
                    tuple(row[k] for k in fields) + (row["bot_key"], "ORDER_SHARES"))
    else:
        cur.execute("SELECT bot_key FROM automation_telegram_bots WHERE bot_key=?", (row["bot_key"],))
        require(not cur.fetchone(), "bot_backup_registration_conflict")
        cur.execute("INSERT INTO automation_telegram_bots (" + ", ".join(BOT_FIELDS) +
                    ") VALUES (" + ", ".join("?" for _ in BOT_FIELDS) + ")",
                    tuple(row[k] for k in BOT_FIELDS))
    require(_same_bot(read_order_bot_registration(conn), row), "bot_backup_projection_mismatch")
    conn.commit()


def recover_order_bot(conn):
    """Recover a selected database from independently encrypted B2 registration.

    A missing object is not a network error. Existing replicas must agree.
    A pre-existing conflicting database row is never overwritten from a
    degraded/partially readable set of replicas.
    """
    import b2_targets as slots
    current = read_order_bot_registration(conn)
    stores, failures, saved = _bot_snapshot()
    target = str(getattr(conn, "active_target", "") or "")
    if saved is None:
        require(not failures and not slots.active_only(), "bot_backup_seed_requires_all_backends")
        require(target and target == os.getenv("ORDER_SHARE_BOT_B2_SEED_TARGET", "").strip().upper(),
                "bot_backup_not_initialized")
        require(current is not None, "bot_backup_seed_registration_missing")
        saved = current
    # Fill only truly missing replica objects, never overwrite a conflict.
    # In isolated mode the selected bucket must already contain the backup.
    missing = [s for s in stores if s[3] is None]
    if missing:
        require(current is None or _same_bot(current, saved), "bot_backup_seed_registration_conflict")
        require(not failures and not slots.active_only(), "bot_backup_replica_unconfirmed")
        for name, client, bucket, _ in missing:
            _bot_write(client, bucket, saved)
    if not _same_bot(current, saved):
        require(not bot_backup_seed_mode(), "bot_backup_seed_registration_conflict")
        require(current is None or (not failures and not slots.active_only()),
                "bot_backup_existing_registration_unconfirmed")
        _project_bot(conn, saved, current)
        state = "restored"
    else:
        state = "verified"
    return {"state": state, "target": target, "backends": [s[0] for s in stores],
            "unconfirmed": failures, "initialized": [s[0] for s in missing]}


def publish_order_bot_change(conn, previous):
    """Before committing an admin change, verify every configured backup replica.

    If a write is partial, attempt to restore the previous encrypted record;
    on any conflict, the next recovery fails closed. No silent failover edits.
    """
    import b2_targets as slots
    require(not slots.active_only(), "bot_backup_edits_require_replication")
    current = read_order_bot_registration(conn)
    require(current is not None and previous is not None and
            current["bot_key"] == previous["bot_key"], "bot_backup_registration_conflict")
    stores, failures, saved = _bot_snapshot()
    require(not failures and saved is not None and all(s[3] is not None for s in stores),
            "bot_backup_replication_unconfirmed")
    require(_same_bot(saved, previous), "bot_backup_previous_registration_conflict")
    if _same_bot(current, previous):
        return
    attempted = []
    try:
        for name, client, bucket, _ in stores:
            attempted.append((client, bucket))
            _bot_write(client, bucket, current)
    except Exception:
        for client, bucket in attempted:
            try:
                _bot_write(client, bucket, previous)
            except Exception:
                pass
        raise DirectoryError("bot_backup_update_unconfirmed") from None
