"""V385 B2 path receipts, independent of HOME/COMPANY and the active TiDB.

A receipt is a recovery hint, never publication or deletion authority. The live
TiDB share policy remains authoritative. A recovered pointer is HEAD-verified
against its recorded bucket before it can be used to relink a missing index.
One bounded, compressed snapshot per customer, source target and physical bucket;
unchanged snapshots do not generate B2 writes. Prior paths are retained in the
snapshot (and in B2 versions) even if a cloud_assets row disappears.
"""
from __future__ import annotations
import gzip
import hashlib
import io
import json
import re
import threading
import time
from flask import jsonify, request
import b2_targets as slots
from database import get_cursor, get_db_connection_for_target, get_row_dict
from tidb_targets import valid_target, selected_target, failover_enabled
from blueprints.b2_test_bp import b2_test_bp
from services.order_b2_safe_cleanup_v279 import _permission
from services.order_cloud_multi_b2 import client_for_backend, config_for_backend, backend_ready

VERSION=385
MAX_ROWS=20000
MAX_RAW=16*1024*1024
MAX_COMPRESSED=4*1024*1024
MAX_GROUPS=4
CACHE_TTL=600
_CACHE={}
_READ_COOLDOWN={}
_LOCK=threading.RLock()
_HEX=re.compile(r"^[a-f0-9]{64}$")
_TABLE="cloud_asset_registry_backup_v385"


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),default=str).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _namespace(customer):
    return hashlib.sha256(str(customer).encode("utf-8")).hexdigest()


def _key(customer,target):
    return f"order-cloud/registry/v385/{_namespace(customer)}/{target}.json.gz"


def _storage_id(cfg):
    return _digest([cfg["endpoint"],cfg["bucket_name"],cfg["key_id"]])


def _not_found(exc):
    response=getattr(exc,"response",{}) or {}
    return (response.get("ResponseMetadata",{}).get("HTTPStatusCode")==404 or
            str(response.get("Error",{}).get("Code") or "") in {"404","NoSuchKey","NotFound"})


def _path_allowed(row,customer,backend):
    if str(row.get("customer_key"))!=str(customer) or row.get("storage_backend")!=backend:
        return False
    sha=str(row.get("sha256") or "")
    key=str(row.get("object_key") or "")
    if not _HEX.fullmatch(sha) or not _HEX.fullmatch(str(row.get("asset_key") or "")):
        return False
    if not key or ".." in key or "\\" in key or len(key)>768:
        return False
    prefix="customers/c_"+_namespace(customer)[:24]+"/"
    if not (key.startswith(prefix) or key.startswith("order-cloud/images/")):
        return False
    return key.rsplit("/",1)[-1].split(".",1)[0]==sha and int(row.get("file_size") or 0)>0


_FIELDS=("asset_key","customer_key","order_number","workflow_key","sha256","object_key",
         "storage_backend","content_type","file_size","thumb_object_key","thumb_sha256",
         "thumb_content_type","thumb_file_size","active","customer_visible")


def _records(rows,customer,backend):
    out=[]
    for row in rows:
        item={k:row.get(k) for k in _FIELDS}
        if not _path_allowed(item,customer,backend):
            continue
        item["file_size"]=int(item["file_size"])
        item["thumb_file_size"]=int(item.get("thumb_file_size") or 0)
        item["active"]=bool(item["active"])
        item["customer_visible"]=bool(item["customer_visible"]) if item["customer_visible"] is not None else None
        out.append(item)
    return out


def _identity(row):
    return (row["asset_key"],row["storage_backend"],row["object_key"],
            str(row.get("thumb_object_key") or ""))


def merge_paths(old,current):
    # These are historical path hints; current metadata wins for the same path.
    rows={_identity(row):row for row in old}
    rows.update({_identity(row):row for row in current})
    if len(rows)>MAX_ROWS:
        raise ValueError("registry_receipt_row_limit")
    return [rows[key] for key in sorted(rows)]


def _encode(body):
    raw=_json(body)
    if len(raw)>MAX_RAW:
        raise ValueError("registry_receipt_raw_limit")
    packed=gzip.compress(raw,mtime=0)
    if len(packed)>MAX_COMPRESSED:
        raise ValueError("registry_receipt_compressed_limit")
    return packed


def _decode(packed,customer,target,backend):
    if len(packed)>MAX_COMPRESSED:
        raise ValueError("registry_receipt_compressed_limit")
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as reader:
        raw=reader.read(MAX_RAW+1)
    if len(raw)>MAX_RAW:
        raise ValueError("registry_receipt_raw_limit")
    body=json.loads(raw)
    if (not isinstance(body,dict) or body.get("version")!=VERSION or
        body.get("customer_key")!=customer or body.get("target")!=target or
        body.get("backend")!=backend or not isinstance(body.get("paths"),list) or
        len(body["paths"])>MAX_ROWS):
        raise ValueError("registry_receipt_scope_mismatch")
    rows=body["paths"]
    if any(not isinstance(r,dict) or not _path_allowed(r,customer,backend) for r in rows):
        raise ValueError("registry_receipt_path_invalid")
    return rows


def _read(customer,target,backend,*,fresh=False):
    cfg=config_for_backend(backend,required=True)
    cache_key=(_storage_id(cfg),customer,target,backend)
    with _LOCK:
        cached=_CACHE.get(cache_key)
        if not fresh and cached and time.monotonic()-cached[0]<CACHE_TTL:
            return cached[1]
    client=client_for_backend(backend)
    try:
        response=client.get_object(Bucket=cfg["bucket_name"],Key=_key(customer,target))
    except Exception as exc:
        if not _not_found(exc):
            raise
        rows=[]
    else:
        stream=response["Body"]
        try:
            rows=_decode(stream.read(MAX_COMPRESSED+1),customer,target,backend)
        finally:
            stream.close()
    with _LOCK:
        if len(_CACHE)>=128:
            _CACHE.pop(next(iter(_CACHE)),None)
        _CACHE[cache_key]=(time.monotonic(),rows)
    return rows


def find_confirmed_path(customer,sha,file_size,*,backends=None):
    """Use B2 receipts only after TiDB's exact/cross-order metadata lookup misses.

    Unknown receipt availability is not proof of object absence. The caller can
    still try its canonical HEAD paths; only a verified object is returned here.
    """
    customer=str(customer)
    sha=str(sha)
    for backend in (backends if backends is not None else slots.operation_backends()):
        if not backend_ready(backend):
            continue
        cfg=config_for_backend(backend,required=True)
        storage_id=_storage_id(cfg)
        with _LOCK:
            if time.monotonic() < _READ_COOLDOWN.get(storage_id,0):
                continue
        client=client_for_backend(backend)
        for target in ("TIDB1","TIDB2"):
            try:
                rows=_read(customer,target,backend)
            except Exception as exc:
                print("[ORDER registry receipt] read unavailable: "+type(exc).__name__,flush=True)
                with _LOCK:
                    _READ_COOLDOWN[storage_id]=time.monotonic()+60
                break  # no repeated reads from a quota-blocked bucket
            for row in rows:
                if row["sha256"]!=sha or (file_size and int(row["file_size"])!=int(file_size)):
                    continue
                try:
                    info=client.head_object(Bucket=cfg["bucket_name"],Key=row["object_key"])
                except Exception as exc:
                    if _not_found(exc):
                        continue
                    break
                size=int(info.get("ContentLength") or 0)
                if size==int(row["file_size"]) and size>0:
                    return backend,row["object_key"],size
    return None


def _ensure_table(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS cloud_asset_registry_backup_v385 (
        customer_key VARCHAR(191) NOT NULL, backend VARCHAR(32) NOT NULL,
        storage_id CHAR(64) NOT NULL, source_digest CHAR(64) NOT NULL,
        source_count BIGINT NOT NULL DEFAULT 0, source_max VARCHAR(40) NOT NULL DEFAULT '',
        checked_at TIMESTAMP NULL DEFAULT NULL,
        PRIMARY KEY(customer_key,backend)
    )""")


def _pending(cur,backend,storage_id,limit):
    # Source count/max stamp select new/changed groups. A bounded weekly refresh
    # catches same-second changes. No B2 list or whole-bucket scan.
    cur.execute("""SELECT a.customer_key, COUNT(*) AS n, MAX(a.updated_at) AS stamp,
        MAX(b.checked_at) AS last_checked, MAX(b.storage_id) AS saved_storage,
        MAX(b.source_count) AS saved_count, MAX(b.source_max) AS saved_stamp
        FROM cloud_assets a LEFT JOIN cloud_asset_registry_backup_v385 b
        ON b.customer_key=a.customer_key AND b.backend=a.storage_backend
        WHERE a.storage_backend=? AND a.object_key IS NOT NULL AND a.object_key<>''
        GROUP BY a.customer_key
        HAVING last_checked IS NULL OR saved_storage<>? OR n<>saved_count
            OR CAST(stamp AS CHAR)>saved_stamp
            OR last_checked < DATE_SUB(CURRENT_TIMESTAMP,INTERVAL 7 DAY)
        ORDER BY last_checked, a.customer_key LIMIT ?""",(backend,storage_id,limit))
    return [str(get_row_dict(r,cur)["customer_key"]) for r in cur.fetchall()]


def _backup_one(conn,customer,target,backend,cfg):
    cur=get_cursor(conn)
    storage_id=_storage_id(cfg)
    # A per-customer marker row serializes writers on the same source TiDB.
    # Target-specific B2 keys avoid cross-target overwrite races.
    cur.execute("""INSERT IGNORE INTO cloud_asset_registry_backup_v385
        (customer_key,backend,storage_id,source_digest) VALUES (?,?,?,?)""",
        (customer,backend,storage_id,""))
    cur.execute("""SELECT storage_id,source_digest FROM cloud_asset_registry_backup_v385
        WHERE customer_key=? AND backend=? FOR UPDATE""",(customer,backend))
    marker=get_row_dict(cur.fetchone(),cur) or {}
    cur.execute("""SELECT asset_key,customer_key,order_number,workflow_key,sha256,
        object_key,storage_backend,content_type,file_size,thumb_object_key,thumb_sha256,
        thumb_content_type,thumb_file_size,active,customer_visible,updated_at
        FROM cloud_assets WHERE customer_key=? AND storage_backend=?
        AND object_key IS NOT NULL AND object_key<>'' ORDER BY asset_key LIMIT ?""",
        (customer,backend,MAX_ROWS+1))
    rows=[get_row_dict(r,cur) for r in cur.fetchall()]
    if len(rows)>MAX_ROWS:
        raise ValueError("registry_receipt_row_limit")
    current=_records(rows,customer,backend)
    digest=_digest(current)
    stamp=max((str(r.get("updated_at") or "") for r in rows),default="")
    saved=marker.get("storage_id")==storage_id and marker.get("source_digest")==digest
    if not saved:
        previous=_read(customer,target,backend,fresh=True)
        combined=merge_paths(previous,current)
        packed=_encode(dict(version=VERSION,customer_key=customer,target=target,
                            backend=backend,source_digest=digest,paths=combined))
        client_for_backend(backend).put_object(Bucket=cfg["bucket_name"],Key=_key(customer,target),
                            Body=packed,ContentType="application/gzip",CacheControl="private, no-store")
        cache_key=(storage_id,customer,target,backend)
        with _LOCK:
            if len(_CACHE)>=128:
                _CACHE.pop(next(iter(_CACHE)),None)
            _CACHE[cache_key]=(time.monotonic(),combined)
    cur.execute("""UPDATE cloud_asset_registry_backup_v385 SET storage_id=?,source_digest=?,
        source_count=?,source_max=?,checked_at=CURRENT_TIMESTAMP WHERE customer_key=? AND backend=?""",
        (storage_id,digest,len(rows),stamp,customer,backend))
    conn.commit()
    return {"written":not saved,"current_paths":len(current),"unclassified_paths":len(rows)-len(current)}


@b2_test_bp.route("/api/order-cloud/assets/registry-backup-v385",methods=["POST"])
def registry_backup():
    denied=_permission()
    if denied:
        return denied
    try:
        body=request.get_json(silent=True)
        if not isinstance(body,dict):
            raise ValueError("expected JSON object")
        target=str(body.get("target") or "").upper()
        if not valid_target(target) or (selected_target() not in ("AUTO",target) and not failover_enabled()):
            raise ValueError("invalid or inactive target")
        backends=body.get("backends")
        if not isinstance(backends,list) or not backends or len(backends)>2 or len(set(backends))!=len(backends):
            raise ValueError("invalid backends")
        if any(b not in slots.operation_backends() for b in backends):
            raise ValueError("inactive backend")
        conn=get_db_connection_for_target(target)
        try:
            cur=get_cursor(conn)
            _ensure_table(cur)
            conn.commit()
            result={}
            # Bound each B2 independently; unavailable bucket never stops its peer.
            for backend in backends:
                try:
                    cfg=config_for_backend(backend,required=True)
                    cur=get_cursor(conn)
                    pending=_pending(cur,backend,_storage_id(cfg),MAX_GROUPS)
                    conn.commit()
                    groups=[]
                    for customer in pending:
                        groups.append(_backup_one(conn,customer,target,backend,cfg))
                    result[backend]={"status":"confirmed","processed":len(groups),
                        "written":sum(int(g["written"]) for g in groups),
                        "current_paths":sum(g["current_paths"] for g in groups),
                        "unclassified_paths":sum(g["unclassified_paths"] for g in groups),
                        "more_possible":len(pending)==MAX_GROUPS}
                except Exception as exc:
                    conn.rollback()
                    result[backend]={"status":"unconfirmed","error":type(exc).__name__}
            return jsonify({"ok":True,"result":{"target":target,"backends":result,
                "deletion_authorized":False,"scope":"path_receipts_not_visibility_authority"}})
        finally:
            conn.close()
    except (ValueError,TypeError) as exc:
        return jsonify({"ok":False,"error":str(exc)}),400
    except Exception as exc:
        print("[ORDER registry backup] "+type(exc).__name__,flush=True)
        return jsonify({"ok":False,"error":"registry_backup_unconfirmed"}),503
