"""Durable cross-target retirement observations. Not a deletion authorization."""
from __future__ import annotations

import json
import re
from database import get_cursor, get_db_connection_for_target
from tidb_targets import target_configured

TARGETS=("TIDB1","TIDB2")
STATES={"PROTECTED","UPLOAD_IN_FLIGHT","UNCONFIRMED","DUAL_HIDDEN_NEEDS_FENCE_AND_LOCAL_PROOF"}
HEX=re.compile(r"^[0-9a-f]{64}$")


def _validated_payload(identity,entry):
    if not HEX.fullmatch(str(identity)) or not isinstance(entry,dict):
        raise ValueError("invalid retirement identity")
    if entry.get("deletion_authorized") is not False or entry.get("state") not in STATES:
        raise ValueError("invalid observation")
    targets=entry.get("targets")
    if not isinstance(targets,dict) or set(targets)!=set(TARGETS):
        raise ValueError("missing dual-target evidence")
    path=str(entry.get("object_key") or "")
    backend=str(entry.get("storage_backend") or "")
    if not path or len(path)>768 or not backend or len(backend)>32:
        raise ValueError("invalid retirement path")
    payload=json.dumps({k:entry[k] for k in ("storage_backend","object_key","targets",
                       "lease_state","state","deletion_authorized")},
                       sort_keys=True,ensure_ascii=False,separators=(",",":"))
    if len(payload.encode("utf-8"))>131072:
        raise ValueError("retirement observation too large")
    return backend,path,payload


def save_observation(identity,entry):
    backend,path,payload=_validated_payload(identity,entry)
    result={}
    for target in TARGETS:
        conn=None
        try:
            if not target_configured(target):
                raise RuntimeError("target_not_configured")
            conn=get_db_connection_for_target(target)
            cur=get_cursor(conn)
            cur.execute("""CREATE TABLE IF NOT EXISTS cloud_b2_retirement_observation_v389 (
                physical_id CHAR(64) NOT NULL PRIMARY KEY,
                storage_backend VARCHAR(32) NOT NULL,
                object_key VARCHAR(768) NOT NULL,
                observation_state VARCHAR(64) NOT NULL,
                observation_json MEDIUMTEXT NOT NULL,
                observed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_retirement_observed_at (observed_at),
                INDEX idx_retirement_observation_state (observation_state)
            )""")
            cur.execute("""INSERT INTO cloud_b2_retirement_observation_v389
                (physical_id,storage_backend,object_key,observation_state,observation_json)
                VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE
                storage_backend=VALUES(storage_backend),object_key=VALUES(object_key),
                observation_state=VALUES(observation_state),
                observation_json=VALUES(observation_json),observed_at=CURRENT_TIMESTAMP""",
                (identity,backend,path,entry["state"],payload))
            conn.commit()
            result[target]="saved"
        except Exception as exc:
            if conn is not None:
                try: conn.rollback()
                except Exception: pass
            print("[V389 retirement observation] "+target+" "+type(exc).__name__,flush=True)
            result[target]="unconfirmed"
        finally:
            if conn is not None:
                conn.close()
    return result
