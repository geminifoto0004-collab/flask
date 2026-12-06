"""Stateless ORDER CDN capability for an already-authorized immutable image.

Render signs a short-lived B2 GET using the selected slot's existing credentials.
The Worker verifies an independent Ed25519 signature before looking up cached bytes.
The Worker needs neither TiDB credentials nor any additional B2 keys.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from functools import lru_cache
from urllib.parse import urlsplit

MAX_SECONDS = 600
_HEX = re.compile(r"[0-9a-f]{64}")
_B2_HOST = re.compile(r"(?:[a-z0-9-]+\.)?s3\.[a-z0-9-]+\.backblazeb2\.com", re.I)


def enabled():
    return str(os.environ.get("ORDER_CDN_V2_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def _base64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@lru_cache(maxsize=2)
def _private_signer(seed):
    # Import lazily so disabled/legacy paths do not require crypto at startup.
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        raw = base64.urlsafe_b64decode(seed + "=" * (-len(seed) % 4))
        return Ed25519PrivateKey.from_private_bytes(raw)
    except (ValueError, TypeError, ImportError):
        return None


def _signature(message):
    seed = str(os.environ.get("ORDER_CDN_ED25519_SEED") or "").strip()
    if seed:
        signer = _private_signer(seed)
        return _base64(signer.sign(message)) if signer else None
    secret = str(os.environ.get("ORDER_CDN_GRANT_KEY") or "")
    if len(secret) >= 32:
        return _base64(hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest())
    return None


def ready_proof():
    """Diagnostic proof only, not a capability to download any image."""
    seed = str(os.environ.get("ORDER_CDN_ED25519_SEED") or "").strip()
    signer = _private_signer(seed) if seed else None
    return _base64(signer.sign(b"ORDER-CDN-HEALTH-20261206")) if signer else None


def grant_url(asset, origin, *, kind="full", seconds=MAX_SECONDS):
    """Return None for unsupported metadata/config; caller keeps authorized B2 GET.

    Hashes are checked against the actual downloaded bytes by the Worker before
    allowing reuse across buckets. No unsigned legacy path is used in v2 mode.
    """
    if not enabled():
        return None
    base = str(os.environ.get("ORDER_CDN_BASE_URL") or "").strip().rstrip("/")
    try:
        endpoint = urlsplit(base)
        upstream = urlsplit(origin)
    except ValueError:
        return None
    if (endpoint.scheme != "https" or not endpoint.hostname
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.path not in ("", "/") or upstream.scheme != "https"
            or not _B2_HOST.fullmatch(upstream.hostname or "")
            or upstream.username or upstream.password or upstream.fragment):
        return None
    if kind not in ("thumb", "full"):
        return None
    asset = asset or {}
    sha = str(asset.get("thumb_sha256" if kind == "thumb" else "sha256") or "").strip().lower()
    customer = str(asset.get("customer_key") or "").strip()
    size = asset.get("thumb_file_size" if kind == "thumb" else "file_size")
    try:
        if size is not None and int(size) > 16 * 1024 * 1024:
            return None
    except (ValueError, TypeError):
        return None
    if not customer or not _HEX.fullmatch(sha):
        return None
    scope = hashlib.sha256(customer.encode("utf-8")).hexdigest()[:24]
    payload = dict(v=2, scope=scope, kind=kind, sha=sha, origin=origin,
                   exp=int(time.time()) + max(1, min(MAX_SECONDS, int(seconds))))
    encoded = _base64(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    sig = _signature(encoded.encode("ascii"))
    return base + "/order-v2/" + encoded + "." + sig if sig else None
