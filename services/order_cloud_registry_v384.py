"""V384 SQL-based cloud path catalogue. No B2 IO and no deletion authority.

cloud_assets remains the live reference index. These rows are metadata evidence
on ONE named TiDB, not proof of physical existence or global retirement.
"""
from __future__ import annotations
import re
from flask import jsonify, request
from database import get_cursor, get_db_connection, get_db_connection_for_target, get_row_dict
from blueprints.b2_test_bp import b2_test_bp
from services.order_b2_safe_cleanup_v279 import _permission
from tidb_targets import valid_target, selected_target, failover_enabled

MAX_PAGE = 500

def visibility_state(row):
    if row.get("order_present") is None or row.get("asset_active") is None:
        return "UNKNOWN"
    if row.get("asset_active") in (False, 0) or row.get("customer_visible") in (False, 0) or row.get("order_active") in (False, 0):
        return "HIDDEN_REFERENCE"
    # Active, visible metadata is a protection flag, not a complete per-link
    # history-scope/public projection. Keep it unless full policy proves otherwise.
    return "PROTECT"

@b2_test_bp.route("/api/order-cloud/assets/registry-v384", methods=["POST"])
def registry_v384():
    denied = _permission()
    if denied:
        return denied
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError("expected JSON object")
        target = str(body.get("target") or "").strip().upper()
        after = str(body.get("after") or "")
        if after and not re.fullmatch(r"[0-9a-f]{64}", after):
            raise ValueError("invalid cursor")
        limit = int(body.get("limit", 200))
        if not 1 <= limit <= MAX_PAGE:
            raise ValueError("invalid page limit")
        hidden_only = body.get("hidden_only") is True
        if target and (not valid_target(target) or
                       (selected_target() not in ("AUTO", target) and not failover_enabled())):
            raise ValueError("invalid or inactive target")
        conn = get_db_connection_for_target(target) if target else get_db_connection()
        try:
            actual = target or str(getattr(conn, "active_target", "") or "").upper()
            if not valid_target(actual):
                raise RuntimeError("target_unconfirmed")
            cur = get_cursor(conn)
            hidden_filter = (" AND o.order_number IS NOT NULL AND "
                             "(a.active=FALSE OR a.customer_visible=FALSE OR o.active=FALSE)"
                             if hidden_only else "")
            cur.execute(
                """SELECT a.asset_key,a.customer_key,a.order_number,a.workflow_key,
                          a.sha256,a.storage_backend,a.object_key,a.thumb_object_key,
                          a.file_size,a.thumb_file_size,a.active AS asset_active,
                          a.customer_visible,o.active AS order_active,
                          o.order_number AS order_present
                   FROM cloud_assets a LEFT JOIN cloud_orders o
                   ON o.order_number=a.order_number AND o.customer_key=a.customer_key
                   WHERE a.asset_key>?""" + hidden_filter +
                " ORDER BY a.asset_key LIMIT ?", (after, limit + 1))
            rows = [get_row_dict(r,cur) for r in cur.fetchall()]
            items = []
            for row in rows[:limit]:
                item = dict(row)
                item["reference_state"] = visibility_state(row)
                item["physical_state"] = "UNVERIFIED"
                item["deletion_authorized"] = False
                items.append(item)
            return jsonify({"ok":True,"result":{"target":actual,"items":items,
                "next_after":str(items[-1]["asset_key"]) if len(rows)>limit else "",
                "scope":"target_local_metadata_only","deletion_authorized":False}})
        finally:
            conn.close()
    except (ValueError,TypeError) as exc:
        return jsonify({"ok":False,"error":str(exc)}),400
    except Exception as exc:
        print("[V384 registry] "+type(exc).__name__,flush=True)
        return jsonify({"ok":False,"error":"registry_unconfirmed"}),503
