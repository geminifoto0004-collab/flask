# -*- coding: utf-8 -*-
from __future__ import annotations

import secrets
import os
import logging
import threading
import time
from datetime import datetime

from database import get_db_connection, get_cursor, get_id_type, get_lastrowid

from .crypto import decrypt_secret, encrypt_secret

_SCHEMA_READY = set()
_ORDER_READY = {}
_ORDER_RETRY_AT = {}
_SETUP_LOCK = threading.RLock()
_LOG = logging.getLogger(__name__)


def _now():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _target(conn):
    return str(getattr(conn, "active_target", "") or "local")


def ensure_schema(conn=None):
    owns = conn is None
    if owns:
        conn = get_db_connection()
    try:
        target = _target(conn)
        with _SETUP_LOCK:
            if target in _SCHEMA_READY:
                return
            cur = get_cursor(conn)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS automation_telegram_bots (
                    id {id_type},
                    bot_key VARCHAR(64) UNIQUE NOT NULL,
                    display_name VARCHAR(120) NOT NULL,
                    plugin_key VARCHAR(64) NOT NULL,
                    bot_username VARCHAR(120),
                    token_encrypted TEXT NOT NULL,
                    token_last4 VARCHAR(8),
                    webhook_secret VARCHAR(255) NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    last_test_at VARCHAR(32),
                    last_error TEXT,
                    created_at VARCHAR(32) NOT NULL,
                    updated_at VARCHAR(32) NOT NULL
                )
                """.format(id_type=get_id_type())
            )
            conn.commit()
            from services.order_share_directory_b2 import bot_backup_enabled
            if not bot_backup_enabled():
                from services.order_share_telegram_bootstrap import bootstrap_if_requested
                bootstrap_if_requested(conn)
            _SCHEMA_READY.add(target)
    finally:
        if owns:
            conn.close()


def _open():
    conn = get_db_connection()
    try:
        ensure_schema(conn)
        return conn
    except Exception:
        conn.close()
        raise


def _order_ready(conn):
    from services.order_share_directory_b2 import bot_backup_enabled, recover_order_bot
    if not bot_backup_enabled():
        return True
    target = _target(conn)
    with _SETUP_LOCK:
        if time.monotonic() < _ORDER_READY.get(target, 0):
            return True
        if time.monotonic() < _ORDER_RETRY_AT.get(target, 0):
            return False
        try:
            result = recover_order_bot(conn)
            _LOG.warning("ORDER Telegram B2 recovery: %s", result)
            conn.rollback()
            _ORDER_READY[target] = time.monotonic() + (60 if result['unconfirmed'] else 3600)
            _ORDER_RETRY_AT.pop(target, None)
            return True
        except Exception as exc:
            conn.rollback()
            # Only fixed error codes emitted by our recovery module are safe.
            from services.order_share_directory_b2 import DirectoryError
            code = str(exc) if isinstance(exc, DirectoryError) else type(exc).__name__
            _LOG.warning("ORDER Telegram B2 recovery unconfirmed: %s", code)
            _ORDER_RETRY_AT[target] = time.monotonic() + 60
            return False


def _order_available(conn):
    if _order_ready(conn):
        return True
    # During an explicit seed-only rollout, preserve the known working source.
    # Never authorize an unverified different target or silently downgrade edits.
    from services.order_share_directory_b2 import bot_backup_seed_mode
    return bot_backup_seed_mode() and _target(conn) == os.getenv("ORDER_SHARE_BOT_B2_SEED_TARGET", "").strip().upper()


def _require_order_ready(conn):
    if not _order_ready(conn):
        raise RuntimeError("ORDER Telegram B2 registration not verified")


def _previous_order(conn, affected):
    from services.order_share_directory_b2 import bot_backup_enabled, read_order_bot_registration
    if not affected or not bot_backup_enabled():
        return None
    _require_order_ready(conn)
    # Serialize actual registration changes with a row lock on the selected DB.
    cur = get_cursor(conn)
    cur.execute("SELECT bot_key FROM automation_telegram_bots WHERE plugin_key=? FOR UPDATE", ("ORDER_SHARES",))
    cur.fetchall()
    previous = read_order_bot_registration(conn)
    if previous is None:
        raise RuntimeError("ORDER Telegram registration not verified")
    return previous


def _commit_order_change(conn, previous):
    from services.order_share_directory_b2 import publish_order_bot_change
    if previous is None:
        conn.commit()
        return
    try:
        publish_order_bot_change(conn, previous)
        conn.commit()
    except Exception:
        conn.rollback()
        with _SETUP_LOCK:
            _ORDER_READY.clear()
            _ORDER_RETRY_AT.clear()
        raise
    with _SETUP_LOCK:
        _ORDER_READY.clear()
        _ORDER_READY[_target(conn)] = time.monotonic() + 3600
        _ORDER_RETRY_AT.clear()


def _row_dict(row):
    if row is None:
        return None
    return dict(row) if not isinstance(row, dict) else dict(row)


def list_bots():
    conn = _open()
    cur = get_cursor(conn)
    try:
        order_ready = _order_available(conn)
        cur.execute(
            """
            SELECT id, bot_key, display_name, plugin_key, bot_username,
                   token_last4, webhook_secret, enabled, is_default,
                   last_test_at, last_error, created_at, updated_at
            FROM automation_telegram_bots
            ORDER BY plugin_key, is_default DESC, id
            """
        )
        return [_row_dict(r) for r in (cur.fetchall() or [])
                if order_ready or _row_dict(r).get("plugin_key") != "ORDER_SHARES"]
    finally:
        conn.close()


def get_bot_by_key(bot_key: str, with_token: bool = False):
    conn = _open()
    cur = get_cursor(conn)
    try:
        order_ready = _order_available(conn)
        cur.execute(
            """
            SELECT id, bot_key, display_name, plugin_key, bot_username,
                   token_encrypted, token_last4, webhook_secret, enabled,
                   is_default, last_test_at, last_error, created_at, updated_at
            FROM automation_telegram_bots
            WHERE bot_key = ?
            """,
            (str(bot_key or "").strip(),),
        )
        row = _row_dict(cur.fetchone())
        if row and row.get("plugin_key") == "ORDER_SHARES" and not order_ready:
            return None
        if row and with_token:
            row["token"] = decrypt_secret(row.pop("token_encrypted"))
        elif row:
            row.pop("token_encrypted", None)
        return row
    finally:
        conn.close()


def get_bot_by_id(bot_id: int, with_token: bool = False):
    conn = _open()
    cur = get_cursor(conn)
    try:
        order_ready = _order_available(conn)
        cur.execute(
            """
            SELECT id, bot_key, display_name, plugin_key, bot_username,
                   token_encrypted, token_last4, webhook_secret, enabled,
                   is_default, last_test_at, last_error, created_at, updated_at
            FROM automation_telegram_bots
            WHERE id = ?
            """,
            (int(bot_id),),
        )
        row = _row_dict(cur.fetchone())
        if row and row.get("plugin_key") == "ORDER_SHARES" and not order_ready:
            return None
        if row and with_token:
            row["token"] = decrypt_secret(row.pop("token_encrypted"))
        elif row:
            row.pop("token_encrypted", None)
        return row
    finally:
        conn.close()


def get_active_bot_for_plugin(plugin_key: str, with_token: bool = True):
    conn = _open()
    cur = get_cursor(conn)
    try:
        order_ready = _order_available(conn)
        cur.execute(
            """
            SELECT id, bot_key, display_name, plugin_key, bot_username,
                   token_encrypted, token_last4, webhook_secret, enabled,
                   is_default, last_test_at, last_error, created_at, updated_at
            FROM automation_telegram_bots
            WHERE plugin_key = ? AND enabled = 1
            ORDER BY is_default DESC, id
            LIMIT 1
            """,
            (str(plugin_key or "").strip().upper(),),
        )
        row = _row_dict(cur.fetchone())
        if row and row.get("plugin_key") == "ORDER_SHARES" and not order_ready:
            return None
        if row and with_token:
            row["token"] = decrypt_secret(row.pop("token_encrypted"))
        elif row:
            row.pop("token_encrypted", None)
        return row
    finally:
        conn.close()


def save_bot(*, bot_key, display_name, plugin_key, token, bot_username="", make_default=True):
    bot_key = str(bot_key or "").strip().lower()
    plugin_key = str(plugin_key or "").strip().upper()
    display_name = str(display_name or "").strip()
    if not bot_key or not display_name or not plugin_key or not token:
        raise ValueError("Datos incompletos")
    encrypted = encrypt_secret(token)
    now = _now()
    conn = _open()
    cur = get_cursor(conn)
    try:
        from services.order_share_directory_b2 import bot_backup_enabled, BOT_USERNAME
        cur.execute("SELECT plugin_key, bot_username FROM automation_telegram_bots WHERE bot_key=?", (bot_key,))
        old = _row_dict(cur.fetchone())
        affected = plugin_key == "ORDER_SHARES" or bool(old and old.get("plugin_key") == "ORDER_SHARES")
        previous = _previous_order(conn, affected)
        if affected and bot_backup_enabled():
            if (previous is None or bot_key != previous["bot_key"] or plugin_key != "ORDER_SHARES"
                    or bot_username.lower() != BOT_USERNAME):
                raise RuntimeError("ORDER Telegram registration identity must be preserved")
        if make_default:
            cur.execute(
                "UPDATE automation_telegram_bots SET is_default = 0, updated_at = ? WHERE plugin_key = ?",
                (now, plugin_key),
            )
        cur.execute("SELECT id FROM automation_telegram_bots WHERE bot_key = ?", (bot_key,))
        existing = cur.fetchone()
        if existing:
            existing_id = _row_dict(existing)["id"]
            cur.execute(
                """
                UPDATE automation_telegram_bots
                SET display_name = ?, plugin_key = ?, bot_username = ?,
                    token_encrypted = ?, token_last4 = ?, enabled = 1,
                    is_default = ?, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    display_name, plugin_key, bot_username, encrypted,
                    str(token)[-4:], 1 if make_default else 0, now, existing_id,
                ),
            )
            bot_id = int(existing_id)
        else:
            webhook_secret = secrets.token_urlsafe(32)[:64]
            cur.execute(
                """
                INSERT INTO automation_telegram_bots
                (bot_key, display_name, plugin_key, bot_username,
                 token_encrypted, token_last4, webhook_secret, enabled,
                 is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    bot_key, display_name, plugin_key, bot_username,
                    encrypted, str(token)[-4:], webhook_secret,
                    1 if make_default else 0, now, now,
                ),
            )
            bot_id = int(get_lastrowid(cur, conn))
        _commit_order_change(conn, previous)
    finally:
        conn.close()
    return get_bot_by_id(bot_id, with_token=True)


def set_default(bot_id: int):
    bot = get_bot_by_id(bot_id)
    if not bot:
        return False
    conn = _open()
    cur = get_cursor(conn)
    now = _now()
    try:
        previous = _previous_order(conn, bot["plugin_key"] == "ORDER_SHARES")
        cur.execute(
            "UPDATE automation_telegram_bots SET is_default = 0, updated_at = ? WHERE plugin_key = ?",
            (now, bot["plugin_key"]),
        )
        cur.execute(
            "UPDATE automation_telegram_bots SET is_default = 1, enabled = 1, updated_at = ? WHERE id = ?",
            (now, int(bot_id)),
        )
        _commit_order_change(conn, previous)
        return True
    finally:
        conn.close()


def set_enabled(bot_id: int, enabled: bool):
    conn = _open()
    cur = get_cursor(conn)
    try:
        cur.execute("SELECT plugin_key FROM automation_telegram_bots WHERE id=?", (int(bot_id),))
        bot = _row_dict(cur.fetchone())
        previous = _previous_order(conn, bool(bot and bot.get("plugin_key") == "ORDER_SHARES"))
        cur.execute(
            "UPDATE automation_telegram_bots SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, _now(), int(bot_id)),
        )
        _commit_order_change(conn, previous)
    finally:
        conn.close()


def mark_test(bot_id: int, error):
    conn = _open()
    cur = get_cursor(conn)
    now = _now()
    try:
        cur.execute(
            """
            UPDATE automation_telegram_bots
            SET last_test_at = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, error, now, int(bot_id)),
        )
        conn.commit()
    finally:
        conn.close()
