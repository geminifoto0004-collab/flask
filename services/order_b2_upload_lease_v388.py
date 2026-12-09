"""V388 persistent leases for physical B2 PUT paths.

All protected signers share the selected Render coordinator, independent of the
desktop's requested metadata target. SQL compares expiry using server time.
Never release on register: a signed URL is still usable until expiry.
A coordinator change is NOT an atomic cross-TiDB failover; drain previously
issued URLs before moving the coordinator. No deletion permission is granted.
"""
from __future__ import annotations
import hashlib
import os
import secrets
import threading
from database import get_cursor, get_db_connection_for_target, get_row_dict
from tidb_targets import preferred_target, valid_target
_LOCK=threading.RLock()
_READY=set()
GRACE_SECONDS=120
MAX_SIGN_SECONDS=3600

class UploadLeaseBusy(RuntimeError):
    pass

def coordinator_target():
    value=str(os.environ.get("ORDER_UPLOAD_LEASE_TARGET") or preferred_target()).strip().upper()
    if not valid_target(value):
        raise ValueError("invalid upload lease coordinator")
    return value

def physical_identity(cfg,object_key):
    # Key rotations/slot aliases must not create independent locks for same bucket.
    endpoint=str(cfg["endpoint"]).strip().lower().rstrip("/")
    bucket=str(cfg["bucket_name"]).strip()
    key=str(object_key)
    if not endpoint or not bucket or not key or len(key)>1024:
        raise ValueError("invalid physical upload identity")
    return hashlib.sha256((endpoint+"\0"+bucket+"\0"+key).encode()).hexdigest()

def _ensure(conn,target):
    with _LOCK:
        if target in _READY:
            return
        cur=get_cursor(conn)
        cur.execute("""CREATE TABLE IF NOT EXISTS cloud_b2_upload_lease_v388 (
            physical_id CHAR(64) NOT NULL PRIMARY KEY,
            lease_owner CHAR(48) NOT NULL,
            lease_until BIGINT NOT NULL,
            INDEX idx_b2_upload_lease_until (lease_until)
        )""")
        conn.commit()
        _READY.add(target)

def acquire_on_connection(conn,identity,seconds,owner):
    cur=get_cursor(conn)
    cur.execute("""INSERT INTO cloud_b2_upload_lease_v388
        (physical_id,lease_owner,lease_until)
        VALUES (?,?,UNIX_TIMESTAMP()+?)
        ON DUPLICATE KEY UPDATE
          lease_owner=IF(lease_until<=UNIX_TIMESTAMP(),VALUES(lease_owner),lease_owner),
          lease_until=IF(lease_until<=UNIX_TIMESTAMP(),VALUES(lease_until),lease_until)""",
        (identity,owner,int(seconds)+GRACE_SECONDS))
    cur.execute("SELECT lease_owner,lease_until,UNIX_TIMESTAMP() AS now_epoch "
                "FROM cloud_b2_upload_lease_v388 WHERE physical_id=?",(identity,))
    row=get_row_dict(cur.fetchone(),cur) or {}
    if row.get("lease_owner")!=owner:
        conn.rollback()
        raise UploadLeaseBusy("UPLOAD_LEASE_BUSY: temporary failure; another PC has a live upload signature")
    if int(row.get("lease_until") or 0)-int(row.get("now_epoch") or 0)<int(seconds):
        conn.rollback()
        raise RuntimeError("UPLOAD_LEASE_UNCONFIRMED")
    conn.commit()
    return int(row["lease_until"])

def reserve(cfg,object_key,seconds):
    seconds=int(seconds)
    if not 1<=seconds<=MAX_SIGN_SECONDS:
        raise ValueError("upload signature TTL exceeds lease contract")
    target=coordinator_target()
    conn=get_db_connection_for_target(target)
    try:
        _ensure(conn,target)
        return acquire_on_connection(conn,physical_identity(cfg,object_key),seconds,secrets.token_hex(24))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def reserve_media_write(cfg,object_key,seconds=600):
    """Legacy proxy/media writes participate in the same physical lease.
    Non-image objects (reports, registry backups) are not image lease entries.
    """
    key=str(object_key or "")
    if key.startswith(("order-cloud/images/","order-cloud/thumbs/","customers/c_")):
        return reserve(cfg,key,seconds)
    return None


def sign_put(client,cfg,object_key,content_type,seconds):
    # Reserve before issuing URL. If signing/HTTP response fails, the lease is
    # intentionally retained because the client may already have received a URL.
    reserve(cfg,object_key,seconds)
    return client.generate_presigned_url("put_object",
        Params={"Bucket":cfg["bucket_name"],"Key":object_key,"ContentType":content_type},
        ExpiresIn=int(seconds),HttpMethod="PUT")
