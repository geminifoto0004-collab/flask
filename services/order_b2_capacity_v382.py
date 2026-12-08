"""V382 bounded READ-ONLY B2 version inventory. Never calls PUT or DELETE.

A completed sweep reports observed stored object-version bytes, not a billing
snapshot or account-wide usage. Each request lists at most two pages per slot.
The encrypted continuation binds the bucket configuration and accumulated totals.
Inactive slots are never contacted. Failures do not return a successful sweep.
"""
import base64
import hashlib
import json
import os
import time

from cryptography.fernet import Fernet, InvalidToken

PAGE_LIMIT = 2
CURSOR_TTL = 14 * 86400


def _codec():
    secret = (os.environ.get("AUTOMATION_MASTER_KEY") or "").strip()
    if len(secret) < 24:
        raise ValueError("capacity_cursor_key_unavailable")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(
        ("ORDER-capacity-v382\0" + secret).encode()).digest()))


def _budget(backend):
    value = os.getenv("ORDER_B2_CAPACITY_BYTES_" + backend.upper(), "")
    try:
        n = int(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _nat(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid_capacity_number")
    return value


def sweep_page(client, cfg, backend, cursor="", *, codec=None, now=None):
    codec = codec or _codec()
    now = int(time.time() if now is None else now)
    binding = hashlib.sha256(json.dumps([
        backend, cfg["bucket_name"], cfg["endpoint"], cfg["key_id"]
    ], separators=(",", ":")).encode()).hexdigest()
    state = dict(binding=binding, key="", version="", bytes=0, versions=0,
                 old_bytes=0, markers=0, pages=0, started_at=now)
    if cursor:
        if not isinstance(cursor, str) or len(cursor) > 16384:
            raise ValueError("invalid_capacity_cursor")
        try:
            state = json.loads(codec.decrypt(cursor.encode(), ttl=CURSOR_TTL))
        except (InvalidToken, ValueError, TypeError):
            raise ValueError("invalid_or_expired_capacity_cursor") from None
        if state.get("binding") != binding:
            raise ValueError("capacity_bucket_changed")
        if now - _nat(state["started_at"]) > CURSOR_TTL:
            raise ValueError("capacity_sweep_expired")
    complete = False
    for _ in range(PAGE_LIMIT):
        kwargs = dict(Bucket=cfg["bucket_name"], MaxKeys=1000)
        if state["key"]:
            kwargs["KeyMarker"] = state["key"]
            if state["version"]:
                kwargs["VersionIdMarker"] = state["version"]
        page = client.list_object_versions(**kwargs)
        if type(page.get("IsTruncated")) is not bool:
            raise ValueError("incomplete_version_listing")
        for row in page.get("Versions", []):
            size = _nat(row["Size"])
            if type(row.get("IsLatest")) is not bool:
                raise ValueError("invalid_version_listing")
            state["bytes"] += size
            state["versions"] += 1
            if not row["IsLatest"]:
                state["old_bytes"] += size
        state["markers"] += len(page.get("DeleteMarkers", []))
        state["pages"] += 1
        if not page["IsTruncated"]:
            complete = True
            break
        pair = (page.get("NextKeyMarker"), page.get("NextVersionIdMarker") or "")
        if not pair[0] or pair == (state["key"], state["version"]):
            raise ValueError("version_listing_cursor_not_advanced")
        state["key"], state["version"] = pair
    limit = _budget(backend)
    percent = (100.0 * state["bytes"] / limit) if complete and limit else None
    return dict(backend=backend, complete=complete, observed_bytes=state["bytes"],
                noncurrent_bytes=state["old_bytes"], versions=state["versions"],
                delete_markers=state["markers"], pages=state["pages"],
                started_at=state["started_at"], observed_at=now,
                configured_budget_bytes=limit, percent=percent,
                alert=("critical" if percent >= 85 else "warning" if percent >= 70 else "normal")
                      if percent is not None else "unconfirmed",
                scope="bucket_object_versions_not_account_billing",
                cursor="" if complete else codec.encrypt(json.dumps(state,
                    separators=(",", ":")).encode()).decode())
