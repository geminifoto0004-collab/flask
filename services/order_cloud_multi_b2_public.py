"""Token-authorized ORDER image redirects for multiple private B2 backends.

Formal read path:
Browser -> Render (prewarmed token/snapshot authorization, TiDB fallback) ->
302 Cloudflare URL -> private B2. Signed B2 URLs remain the fallback when the
CDN is not configured for the asset's storage backend.

Render never downloads or returns image bytes.  The same canonical cloud object is
used for card, detail and full-image reads; this module never copies or moves images.
"""
from __future__ import annotations

from services.order_share_links import share_token_hash

from datetime import datetime
import hashlib
import re
import threading
import time
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from flask import Response, has_request_context, redirect, request

from blueprints.b2_test_bp import b2_test_bp
from database import get_cursor, get_db_connection, get_row_dict
from services.order_cloud_asset_service import _cdn_asset_url
from services.order_b2_metrics import instrument_client
from services.order_cloud_multi_b2 import PRIMARY, SECONDARY, config_for_backend
from services.order_share_image_policy import asset_allowed

_ALLOWED_BACKENDS = {PRIMARY, SECONDARY}
_CLIENTS = {}
_CLIENTS_LOCK = threading.Lock()


def _region_from_endpoint(endpoint):
    host = str(urlparse(str(endpoint or '')).hostname or '').lower()
    match = re.search(r'(?:^|\.)s3\.([^.]+)\.backblazeb2\.com$', host)
    if match:
        return match.group(1)
    return 'us-east-1'


def _cached_client(backend):
    """Return a cached Backblaze S3 client that is forced to AWS SigV4."""
    backend = str(backend or PRIMARY).strip().lower()
    if backend not in _ALLOWED_BACKENDS:
        backend = PRIMARY
    cfg = config_for_backend(backend, required=True)
    cache_key = (backend, cfg['endpoint'], cfg['key_id'])
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(cache_key)
        if client is None:
            client = boto3.client(
                's3',
                endpoint_url=cfg['endpoint'],
                aws_access_key_id=cfg['key_id'],
                aws_secret_access_key=cfg['application_key'],
                region_name=_region_from_endpoint(cfg['endpoint']),
                config=Config(
                    signature_version='s3v4',
                    s3={'addressing_style': 'path'},
                ),
            )
            client = instrument_client(client, backend=backend, component="public_reader")
            _CLIENTS[cache_key] = client
        return client, cfg


def _parse_expiry(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value).strip().replace('Z', '+00:00')
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except Exception:
        return None


def _authorized_asset(token, asset_key):
    """All aliases authorize the same visible customer data before signing."""
    from services.order_public_share_fast import _asset_for_share
    try:
        _share, asset, error = _asset_for_share(token, asset_key)
        return asset, error, 'share-policy'
    except Exception as exc:
        print(f'[WARN] ORDER media policy unavailable: {type(exc).__name__}')
        return None, Response('Servicio temporalmente no disponible.', 503, mimetype='text/plain'), 'share-policy-unavailable'


def _signed_get(asset, seconds=600):
    backend = str((asset or {}).get('storage_backend') or PRIMARY).strip().lower()
    if backend not in _ALLOWED_BACKENDS:
        backend = PRIMARY
    # Browser image failures retry this same authenticated share endpoint once
    # with b2_failover=1. This signs the exact indexed object key on the other
    # configured B2; it never guesses a key or bypasses share authorization.
    if has_request_context() and request.args.get('b2_failover') == '1':
        backend = SECONDARY if backend == PRIMARY else PRIMARY
        config_for_backend(backend, required=True)
    cdn_url = _cdn_asset_url(dict(asset, storage_backend=backend))
    if cdn_url:
        return cdn_url, backend
    client, cfg = _cached_client(backend)
    url = client.generate_presigned_url(
        'get_object',
        Params={'Bucket': cfg['bucket_name'], 'Key': asset['object_key']},
        ExpiresIn=int(seconds),
    )
    if 'X-Amz-Algorithm=AWS4-HMAC-SHA256' not in str(url):
        raise RuntimeError('public B2 GET presigned URL is not AWS Signature V4')
    return url, backend


def _timing_headers(resp, auth_mode, auth_ms, sign_ms, total_ms):
    resp.headers['X-Order-Media-Auth'] = str(auth_mode or 'unknown')
    resp.headers['X-Order-Media-Auth-MS'] = f'{auth_ms:.1f}'
    resp.headers['X-Order-Media-Sign-MS'] = f'{sign_ms:.1f}'
    resp.headers['X-Order-Media-App-MS'] = f'{total_ms:.1f}'
    resp.headers['Server-Timing'] = (
        f'order_media_auth;dur={auth_ms:.1f}, '
        f'order_media_sign;dur={sign_ms:.1f}, '
        f'order_media_app;dur={total_ms:.1f}'
    )
    return resp


@b2_test_bp.before_app_request
def _multi_b2_public_media_interceptor():
    path = request.path or ''
    if not path.startswith('/share/') or request.method != 'GET':
        return None
    parts = path.strip('/').split('/')
    if len(parts) != 4 or parts[2] not in ('image', 'asset', 'thumb'):
        return None

    started = time.perf_counter()
    auth_started = started
    asset, error, auth_mode = _authorized_asset(parts[1], parts[3])
    auth_ms = (time.perf_counter() - auth_started) * 1000.0
    if error:
        total_ms = (time.perf_counter() - started) * 1000.0
        error.headers['X-Order-Media-Mode'] = 'direct-b2-redirect-memory-first-sigv4'
        return _timing_headers(error, auth_mode, auth_ms, 0.0, total_ms)

    sign_started = time.perf_counter()
    try:
        url, backend = _signed_get(asset, seconds=600)
        sign_ms = (time.perf_counter() - sign_started) * 1000.0
        resp = redirect(url, code=302)
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['X-Order-Media-Mode'] = 'direct-b2-redirect-memory-first-sigv4'
        if _cdn_asset_url(asset):
            resp.headers['X-Order-Media-Mode'] = 'cloudflare-cdn-redirect-memory-first'
        resp.headers['X-Order-Storage-Backend'] = backend
        if parts[2] != 'image':
            resp.headers['X-Order-Legacy-Media-Alias'] = parts[2]
        total_ms = (time.perf_counter() - started) * 1000.0
        return _timing_headers(resp, auth_mode, auth_ms, sign_ms, total_ms)
    except Exception as exc:
        sign_ms = (time.perf_counter() - sign_started) * 1000.0
        resp = Response('Imagen temporalmente no disponible.', 503, mimetype='text/plain')
        resp.headers['X-Order-Media-Mode'] = 'direct-b2-redirect-memory-first-sigv4'
        resp.headers['X-Order-Media-Error'] = type(exc).__name__
        total_ms = (time.perf_counter() - started) * 1000.0
        return _timing_headers(resp, auth_mode, auth_ms, sign_ms, total_ms)
