"""V384 SQL-based cloud path catalogue. No B2 IO and no deletion authority.

cloud_assets remains the live reference index. These rows are metadata evidence
on ONE named TiDB, not proof of physical existence or global retirement.
"""
from __future__ import annotations
import re
import json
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

def classify_page(cur, rows):
    """Project each parent with the public HTML policy; union all active shares."""
    from services.order_public_share_fast import _filter_space, _normalize_share_policy
    from services.order_media_lifecycle import pending_pickup
    from services.order_share_image_policy import bool_default
    import copy
    customers = sorted({str(r.get("customer_key") or "") for r in rows} - {""})
    shares = {}
    if customers:
        marks = ",".join(["?"] * len(customers))
        cur.execute("SELECT token_hash,customer_key,history_scope,status_filter_mode,show_images,show_workflow_images,show_pdf_pages "
                    "FROM cloud_share_tokens WHERE status='active' AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP) "
                    "AND customer_key IN (" + marks + ")", tuple(customers))
        tokens = [get_row_dict(raw,cur) for raw in cur.fetchall()]
        for token in tokens:
            token = _normalize_share_policy(dict(token))
            token["order_visibility"] = {}
            shares.setdefault(str(token["customer_key"]), []).append(token)
        by_hash = {t["token_hash"]:t for group in shares.values() for t in group}
        hashes = list(by_hash)
        for offset in range(0,len(hashes),200):
            part=hashes[offset:offset+200]
            cur.execute("SELECT token_hash,order_number,show_order,show_images,show_workflow_images,show_logistics "
                        "FROM cloud_share_order_visibility WHERE token_hash IN ("+
                        ",".join(["?"]*len(part))+")",tuple(part))
            for raw in cur.fetchall():
                v=get_row_dict(raw,cur)
                if v["token_hash"] in by_hash:
                    by_hash[v["token_hash"]]["order_visibility"][str(v["order_number"])] = {
                        "show_order":bool_default(v.get("show_order"),False),
                        **{k:None if v.get(k) is None else bool_default(v[k])
                           for k in ("show_images","show_workflow_images","show_logistics")}}
    out=[]
    for row in rows:
        item={k:v for k,v in row.items() if k!="render_payload"}
        state=visibility_state(row)
        if state=="PROTECT":
            try:
                payload=row.get("render_payload")
                order=copy.deepcopy(payload) if isinstance(payload,dict) else json.loads(payload)
                if not isinstance(order,dict) or str(order.get("order_number") or "")!=str(row["order_number"]):
                    raise ValueError("order_payload_unconfirmed")
                if pending_pickup(order):
                    state="PROTECT"
                else:
                    asset=dict(item,active=bool(row["asset_active"]))
                    order["assets"]=[asset]
                    state="HIDDEN_REFERENCE"
                    for token in shares.get(str(row["customer_key"]),[]):
                        projected=_filter_space({"orders":[copy.deepcopy(order)]},token)
                        if any(str(a.get("asset_key"))==str(row["asset_key"])
                               for o in projected.get("orders",[]) for a in o.get("assets",[])):
                            state="PROTECT"
                            break
            except Exception:
                state="UNKNOWN"
        item.update(reference_state=state,physical_state="UNVERIFIED",deletion_authorized=False)
        out.append(item)
    return out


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
        policy_projection = body.get("policy_projection") is True
        if target and (not valid_target(target) or
                       (selected_target() not in ("AUTO", target) and not failover_enabled())):
            raise ValueError("invalid or inactive target")
        conn = get_db_connection_for_target(target) if target else get_db_connection()
        try:
            actual = target or str(getattr(conn, "active_target", "") or "").upper()
            if not valid_target(actual):
                raise RuntimeError("target_unconfirmed")
            cur = get_cursor(conn)
            # Old V384 exporter expects a dense SQL-filtered page. V385 opts
            # into the public-policy projection and accepts sparse pages.
            hidden_filter = (" AND o.order_number IS NOT NULL AND "
                "(a.active=FALSE OR a.customer_visible=FALSE OR o.active=FALSE)"
                if hidden_only and not policy_projection else "")
            cur.execute(
                """SELECT a.asset_key,a.customer_key,a.order_number,a.workflow_key,a.asset_type,a.content_type,
                          a.sha256,a.storage_backend,a.object_key,a.thumb_object_key,
                          a.file_size,a.thumb_file_size,a.active AS asset_active,
                          a.customer_visible,o.active AS order_active,
                          o.order_number AS order_present,o.render_payload
                   FROM cloud_assets a LEFT JOIN cloud_orders o
                   ON o.order_number=a.order_number AND o.customer_key=a.customer_key
                   WHERE a.asset_key>?""" + hidden_filter +
                " ORDER BY a.asset_key LIMIT ?", (after, limit + 1))
            rows = [get_row_dict(r,cur) for r in cur.fetchall()]
            scanned=rows[:limit]
            items=(classify_page(cur,scanned) if policy_projection else [\n                dict({k:v for k,v in row.items() if k!="render_payload"},\n                     reference_state=visibility_state(row),physical_state="UNVERIFIED",deletion_authorized=False)\n                for row in scanned])
            if hidden_only and policy_projection:
                items=[item for item in items if item["reference_state"]=="HIDDEN_REFERENCE"]
            return jsonify({"ok":True,"result":{"target":actual,"items":items,
                "next_after":str(scanned[-1]["asset_key"]) if len(rows)>limit else "",
                "scanned":len(scanned),"scope":"target_local_metadata_only","deletion_authorized":False}})
        finally:
            conn.close()
    except (ValueError,TypeError) as exc:
        return jsonify({"ok":False,"error":str(exc)}),400
    except Exception as exc:
        print("[V384 registry] "+type(exc).__name__,flush=True)
        return jsonify({"ok":False,"error":"registry_unconfirmed"}),503
