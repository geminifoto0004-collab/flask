"""Small, read-only public share revision/permission check.

No image URLs, payload bytes, customer data, or storage secrets in the response.
The page and probe use the exact persisted snapshot digest, not a clock-based
revision or the signed image URL. Same content survives backend switches.
"""
import hashlib
import json
from datetime import datetime, timezone

_FIELDS = ("token_hash", "customer_key", "mode", "status", "source_site",
           "expires_at", "history_scope", "status_filter_mode", "include_cancelled",
           "show_pdf_pages", "allow_report_pdf_download", "show_images",
           "show_workflow_images", "order_visibility")

def snapshot_digest(raw):
    if isinstance(raw, str):
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if isinstance(raw, (bytes, bytearray)):
        return hashlib.sha256(raw).hexdigest()
    return ""

def revision(share, digest):
    policy = {k: share.get(k) for k in _FIELDS}
    # History-scope membership can change at the UTC date boundary without a sync.
    if str(share.get("history_scope") or "current") != "all":
        policy["scope_day"] = datetime.now(timezone.utc).date().isoformat()
    canonical = json.dumps([policy, str(digest or "").lower()], sort_keys=True,
                           separators=(",", ":"), default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

def read_state(token):
    from flask import jsonify
    from database import get_db_connection, get_cursor, get_row_dict
    from services import order_public_share_fast as fast
    from services.order_share_links import share_token_hash

    def reply(payload, status=200):
        response = jsonify(payload)
        response.status_code = status
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response

    try:
        fast._ensure_share_columns()
        token_hash = share_token_hash(token)
        conn = get_db_connection()
        try:
            cur = get_cursor(conn)
            # No LONGTEXT payload leaves TiDB. Policy + revision come from the
            # same selected backend; permission overrides are read there too.
            cur.execute("""SELECT s.token_hash, s.customer_key, s.mode, s.status, s.source_site,
                          s.expires_at, s.history_scope, s.status_filter_mode, s.include_cancelled,
                          s.show_pdf_pages, s.allow_report_pdf_download, s.show_images,
                          s.show_workflow_images, SHA2(p.payload,256) AS snapshot_revision
                     FROM cloud_share_tokens s
                     LEFT JOIN cloud_customer_share_snapshot p ON p.customer_key=s.customer_key
                     WHERE s.token_hash=? LIMIT 1""", (token_hash,))
            row = cur.fetchone()
            share = dict(get_row_dict(row, cur) or {}) if row else None
            state = fast._share_state(share)
            if state != "active":
                return reply({"ok":False,"state":state},404 if state=="not_found" else 410)
            if str(share.get("token_hash") or "") != token_hash:
                return reply({"ok":False,"state":"unavailable"},503)
            digest = share.pop("snapshot_revision", None)
            share["order_visibility"] = fast._read_order_visibility(cur,token_hash)
            fast._normalize_share_policy(share)
            return reply({"ok":True,"revision":revision(share,digest)})
        finally:
            conn.close()
    except Exception:
        return reply({"ok":False,"state":"unavailable"},503)
