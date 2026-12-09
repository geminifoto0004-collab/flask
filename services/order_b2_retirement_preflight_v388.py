"""Read-only exact physical-path retirement preflight for both TiDBs.

This is evidence, NOT a deletion fence. No destructive operation can be
authorized while policy/registration writers and old signed PUTs can race.
"""
from __future__ import annotations
import json
import re
import b2_targets as slots
from flask import jsonify, request
from database import get_cursor,get_db_connection_for_target,get_row_dict
from blueprints.b2_test_bp import b2_test_bp
from services.order_b2_safe_cleanup_v279 import _permission
from services.order_b2_upload_lease_v388 import physical_identity,coordinator_target
from services.order_cloud_registry_v384 import classify_page
from services.order_media_lifecycle import pending_pickup
from tidb_targets import target_configured

MAX_PATHS=10
MAX_REFS=200

def allowed_path(path):
    return (isinstance(path,str) and 0<len(path)<=768 and ".." not in path and
            path.startswith(("order-cloud/images/","order-cloud/thumbs/","customers/c_")) and
            re.fullmatch(r"[a-f0-9]{64}\.(?:jpg|jpeg|png|webp)",path.rsplit("/",1)[-1]) is not None)

def _same_bucket(cfg,other):
    return (str(cfg.get("endpoint") or "").lower().rstrip("/"),
            cfg.get("bucket_name"))==(str(other.get("endpoint") or "").lower().rstrip("/"),
            other.get("bucket_name"))

def _aliases(backend):
    cfg=slots.config(backend,required=True)
    aliases=[]
    for name in slots.operation_backends():
        other=slots.config(name,required=False)
        if other.get("configured") and _same_bucket(cfg,other):
            aliases.append(name)
    return cfg,aliases

def _target_refs(target,aliases,path):
    if not target_configured(target):
        return {"state":"unconfirmed","reason":"target_not_configured"}
    conn=get_db_connection_for_target(target)
    try:
        cur=get_cursor(conn)
        cur.execute("""SELECT a.asset_key,a.customer_key,a.order_number,a.workflow_key,
            a.asset_type,a.content_type,a.sha256,a.storage_backend,a.object_key,
            a.thumb_object_key,a.file_size,a.thumb_file_size,a.active AS asset_active,
            a.customer_visible,o.active AS order_active,o.order_number AS order_present,o.render_payload
            FROM cloud_assets a LEFT JOIN cloud_orders o
            ON o.order_number=a.order_number AND o.customer_key=a.customer_key
            WHERE a.storage_backend IN ("""+",".join(["?"]*len(aliases))+
            ") AND (a.object_key=? OR a.thumb_object_key=?) ORDER BY a.asset_key LIMIT ?",
            (*aliases,path,path,MAX_REFS+1))
        rows=[get_row_dict(r,cur) for r in cur.fetchall()]
        if not rows or len(rows)>MAX_REFS:
            return {"state":"unconfirmed","reason":"references_missing_or_truncated"}
        classified=classify_page(cur,rows)
        if len(classified)!=len(rows):
            return {"state":"unconfirmed","reason":"classification_incomplete"}
        states=[]
        for raw,entry in zip(rows,classified):
            state=entry.get("reference_state")
            # Even an inactive row with pending pickup or incomplete parent data
            # is not enough evidence to delete bytes.
            try:
                payload=raw.get("render_payload")
                order=payload if isinstance(payload,dict) else json.loads(payload)
                if not isinstance(order,dict) or str(order.get("order_number") or "")!=str(raw["order_number"]):
                    state="UNKNOWN"
                elif pending_pickup(order):
                    state="PROTECT"
            except Exception:
                state="UNKNOWN"
            states.append(state)
        state=("protected" if "PROTECT" in states else
               "all_hidden" if all(s=="HIDDEN_REFERENCE" for s in states) else "unconfirmed")
        return {"state":state,"references":len(rows),"protected":states.count("PROTECT"),
                "unknown":sum(s not in ("PROTECT","HIDDEN_REFERENCE") for s in states),
                "asset_keys":[str(r["asset_key"]) for r in rows]}
    finally:
        conn.close()

def _lease_state(identity):
    """Both targets may contain signatures issued before a target switch."""
    from services.order_b2_upload_lease_v388 import _ensure
    confirmed=0
    for target in ("TIDB1","TIDB2"):
        try:
            if not target_configured(target):
                continue
            conn=get_db_connection_for_target(target)
            try:
                _ensure(conn,target)
                cur=get_cursor(conn)
                cur.execute("SELECT lease_until,UNIX_TIMESTAMP() AS now_epoch "
                            "FROM cloud_b2_upload_lease_v388 WHERE physical_id=?",(identity,))
                raw=cur.fetchone()
                if raw:
                    row=get_row_dict(raw,cur) or {}
                    if int(row["lease_until"])>int(row["now_epoch"]):
                        return "active"
                confirmed+=1
            finally:
                conn.close()
        except Exception:
            continue
    return "clear_in_current_coordinator" if confirmed==2 else "unconfirmed"


def classify_outcome(targets,lease):
    states=[targets.get(t,{}).get("state") for t in ("TIDB1","TIDB2")]
    if "protected" in states:
        return "PROTECTED"
    if lease=="active":
        return "UPLOAD_IN_FLIGHT"
    if states==["all_hidden","all_hidden"] and lease=="clear_in_current_coordinator":
        return "DUAL_HIDDEN_NEEDS_FENCE_AND_LOCAL_PROOF"
    return "UNCONFIRMED"

@b2_test_bp.route("/api/order-cloud/assets/retirement-preflight-v388",methods=["POST"])
def retirement_preflight():
    denied=_permission()
    if denied:
        return denied
    try:
        body=request.get_json(silent=True)
        items=body.get("items") if isinstance(body,dict) else None
        persist=body.get("persist_observations") is True if isinstance(body,dict) else False
        if not isinstance(items,list) or not 1<=len(items)<=MAX_PATHS:
            raise ValueError("expected 1..10 physical paths")
        result=[]
        unavailable=set()
        for item in items:
            if not isinstance(item,dict):
                raise ValueError("invalid path item")
            path=item.get("object_key")
            backend=item.get("storage_backend")
            if backend not in slots.operation_backends() or not allowed_path(path):
                raise ValueError("invalid physical path")
            cfg,aliases=_aliases(backend)
            identity=physical_identity(cfg,path)
            targets={}
            for target in ("TIDB1","TIDB2"):
                if target in unavailable:
                    targets[target]={"state":"unconfirmed","reason":"target_unavailable"}
                    continue
                try:
                    targets[target]=_target_refs(target,aliases,path)
                except Exception:
                    unavailable.add(target)
                    targets[target]={"state":"unconfirmed","reason":"target_unavailable"}
            try:
                lease=_lease_state(identity)
            except Exception:
                lease="unconfirmed"
            entry=dict(storage_backend=backend,object_key=path,targets=targets,
                lease_state=lease,state=classify_outcome(targets,lease),deletion_authorized=False)
            if persist:
                from services.order_b2_retirement_registry_v389 import save_observation
                entry["persisted_targets"]=save_observation(identity,entry)
            result.append(entry)
        return jsonify({"ok":True,"result":{"items":result,
            "scope":"dual_tidb_read_only_preflight","deletion_authorized":False}})
    except (ValueError,TypeError) as exc:
        return jsonify({"ok":False,"error":str(exc)}),400
    except Exception as exc:
        print("[V388 retirement preflight] "+type(exc).__name__,flush=True)
        return jsonify({"ok":False,"error":"retirement_preflight_unconfirmed"}),503
