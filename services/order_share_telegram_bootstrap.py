"""Explicit, one-time migration of the ORDER Telegram registration.

This is setup, not read failover. Normal lookups never use an inactive DB.
Existing destination rows (including disabled rows) are authoritative.
No customer rows, tokens in plaintext, or share policies are copied.
"""
import logging
import os

_LOG = logging.getLogger(__name__)
_USERNAME = "xingwangorderlinkbot"
_PLUGIN = "ORDER_SHARES"
_COLUMNS = (
    "bot_key", "display_name", "plugin_key", "bot_username", "token_encrypted",
    "token_last4", "webhook_secret", "enabled", "is_default", "created_at", "updated_at",
)


def bootstrap(conn):
    """Return a safe diagnostic; at most one explicitly selected source read."""
    from tidb_targets import valid_target

    source = os.getenv("ORDER_SHARE_BOT_BOOTSTRAP_SOURCE", "").strip().upper()
    target = os.getenv("ORDER_SHARE_BOT_BOOTSTRAP_TARGET", "").strip().upper()
    if not source and not target:
        return "not_requested"
    if not valid_target(source) or not valid_target(target) or source == target:
        return "invalid_configuration"
    if str(getattr(conn, "active_target", "")).upper() != target:
        return "not_selected"
    # Do not relax the application's isolation contract for setup.
    if os.getenv("ORDER_RECOVERY_ISOLATED", "").strip().lower() in {"1", "true", "yes", "on"}:
        return "isolated"

    from database import get_cursor, get_db_connection_for_target
    from blueprints.automation_hub.crypto import decrypt_secret

    other = None
    try:
        cur = get_cursor(conn)
        cur.execute(
            "SELECT bot_key FROM automation_telegram_bots "
            "WHERE LOWER(bot_username)=? AND plugin_key=? LIMIT 1",
            (_USERNAME, _PLUGIN),
        )
        if cur.fetchone():
            return "already_registered"

        other = get_db_connection_for_target(source, pooled=False)
        source_cur = get_cursor(other)
        source_cur.execute(
            "SELECT " + ", ".join(_COLUMNS) + " FROM automation_telegram_bots "
            "WHERE LOWER(bot_username)=? AND plugin_key=? LIMIT 2",
            (_USERNAME, _PLUGIN),
        )
        rows = source_cur.fetchall() or []
        if len(rows) != 1:
            return "source_missing_or_ambiguous"
        row = dict(rows[0])
        if not row.get("bot_key") or not row.get("webhook_secret") or not decrypt_secret(row.get("token_encrypted")):
            return "invalid_source_registration"

        # Preserve any pre-existing destination registration, even if renamed
        # or disabled. A duplicate-key race fails closed rather than overwriting.
        cur.execute("SELECT bot_key FROM automation_telegram_bots WHERE bot_key=?", (row["bot_key"],))
        if cur.fetchone():
            return "destination_key_exists"
        cur.execute(
            "INSERT INTO automation_telegram_bots (" + ", ".join(_COLUMNS) +
            ") VALUES (" + ", ".join("?" for _ in _COLUMNS) + ")",
            tuple(row.get(key) for key in _COLUMNS),
        )
        conn.commit()
        return "copied"
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return "migration_failed"
    finally:
        if other is not None:
            try:
                other.close()
            except Exception:
                pass


def bootstrap_if_requested(conn):
    result = bootstrap(conn)
    if result not in {"not_requested", "not_selected"}:
        _LOG.warning("ORDER Telegram registration bootstrap: %s", result)
    return result
