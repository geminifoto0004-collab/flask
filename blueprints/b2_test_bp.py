"""Temporary Backblaze B2 tests plus isolated ORDER cloud gateway routes.

The ORDER cloud routes remain here temporarily because this blueprint is already
registered by app.py. Business/storage logic lives in services/order_cloud_service.py.
"""

import gzip
import io
import json
import os
import uuid
import zlib

import boto3
from botocore.exceptions import ClientError
from flask import Blueprint, Response, jsonify, redirect, render_template, request

b2_test_bp = Blueprint("b2_test", __name__)

TEST_IMAGE_KEY = "_test/images/1884e39ec9c149838a9e0b73197a34ad.png"


def _b2_config():
    values = {
        "key_id": (os.environ.get("B2_KEY_ID") or "").strip(),
        "application_key": (os.environ.get("B2_APPLICATION_KEY") or "").strip(),
        "bucket_name": (os.environ.get("B2_BUCKET_NAME") or "").strip(),
        "endpoint": (os.environ.get("B2_ENDPOINT") or "").strip().rstrip("/"),
    }
    missing = [env_name for env_name, value in (
        ("B2_KEY_ID", values["key_id"]),
        ("B2_APPLICATION_KEY", values["application_key"]),
        ("B2_BUCKET_NAME", values["bucket_name"]),
        ("B2_ENDPOINT", values["endpoint"]),
    ) if not value]
    return values, missing


def _client(cfg):
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpoint"],
        aws_access_key_id=cfg["key_id"],
        aws_secret_access_key=cfg["application_key"],
    )


@b2_test_bp.route("/api/test-b2", methods=["GET"])
def test_b2():
    cfg, missing = _b2_config()
    if missing:
        return jsonify({"ok": False, "step": "environment", "missing": missing}), 500
    test_key = "_test/render_connection_test.txt"
    test_content = b"RENDER TO BACKBLAZE B2 TEST OK"
    s3 = None
    uploaded = False
    try:
        s3 = _client(cfg)
        s3.put_object(Bucket=cfg["bucket_name"], Key=test_key, Body=test_content, ContentType="text/plain")
        uploaded = True
        obj = s3.get_object(Bucket=cfg["bucket_name"], Key=test_key)
        if obj["Body"].read() != test_content:
            raise RuntimeError("Downloaded B2 test content does not match")
        s3.delete_object(Bucket=cfg["bucket_name"], Key=test_key)
        uploaded = False
        try:
            s3.head_object(Bucket=cfg["bucket_name"], Key=test_key)
            raise RuntimeError("B2 test object still exists after deletion")
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = exc.response.get("Error", {}).get("Code")
            if status != 404 and code not in ("404", "NoSuchKey", "NotFound"):
                raise
        return jsonify({"ok": True, "message": "Render -> Backblaze B2 TEST SUCCESS", "bucket": cfg["bucket_name"], "upload": "OK", "read": "OK", "delete": "OK"})
    except Exception as exc:
        if uploaded and s3 is not None:
            try:
                s3.delete_object(Bucket=cfg["bucket_name"], Key=test_key)
            except Exception:
                pass
        result = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if isinstance(exc, ClientError):
            result["error_code"] = exc.response.get("Error", {}).get("Code")
            result["http_status"] = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return jsonify(result), 500


@b2_test_bp.route("/api/test-b2-image", methods=["POST"])
def test_b2_image():
    cfg, missing = _b2_config()
    if missing:
        return jsonify({"ok": False, "step": "environment", "missing": missing}), 500
    image = request.files.get("image")
    if image is None or not image.filename:
        return jsonify({"ok": False, "error": "multipart field 'image' is required"}), 400
    content_type = (image.mimetype or "").lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        return jsonify({"ok": False, "error": "Only JPEG, PNG and WEBP are allowed for this test", "content_type": content_type}), 400
    data = image.read()
    if not data:
        return jsonify({"ok": False, "error": "Image is empty"}), 400
    if len(data) > 15 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Image exceeds 15 MB test limit"}), 413
    extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[content_type]
    object_key = f"_test/images/{uuid.uuid4().hex}{extension}"
    try:
        s3 = _client(cfg)
        s3.put_object(Bucket=cfg["bucket_name"], Key=object_key, Body=data, ContentType=content_type)
        info = s3.head_object(Bucket=cfg["bucket_name"], Key=object_key)
        return jsonify({"ok": True, "message": "PC -> Render -> Backblaze B2 IMAGE UPLOAD SUCCESS", "bucket": cfg["bucket_name"], "object_key": object_key, "original_filename": image.filename, "content_type": content_type, "uploaded_bytes": len(data), "b2_size": info.get("ContentLength")})
    except Exception as exc:
        result = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if isinstance(exc, ClientError):
            result["error_code"] = exc.response.get("Error", {}).get("Code")
            result["http_status"] = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return jsonify(result), 500


@b2_test_bp.route("/share/test", methods=["GET"])
def share_test():
    html = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Estado del pedido</title><style>body{margin:0;background:#f5f6f8;font-family:Arial,sans-serif;color:#222}.wrap{max-width:760px;margin:0 auto;padding:22px 14px}.card{background:#fff;border-radius:14px;padding:22px;box-shadow:0 2px 12px rgba(0,0,0,.08)}h1{font-size:24px;margin:0 0 18px}.status{display:inline-block;background:#fff3cd;padding:7px 12px;border-radius:20px;font-weight:700}.row{margin:10px 0}.label{color:#777}.photo{width:100%;height:auto;margin-top:20px;border-radius:10px;display:block}.note{font-size:13px;color:#888;margin-top:16px}</style></head><body><div class="wrap"><div class="card"><h1>Estado del pedido</h1><div class="row"><span class="label">Pedido:</span> G-TEST-001</div><div class="row"><span class="label">Estado:</span> <span class="status">En producción</span></div><div class="row"><span class="label">Actualización:</span> Prueba de Render + B2 privado</div><img class="photo" src="/share/test/image" alt="Imagen del pedido"><div class="note">Página temporal de prueba.</div></div></div></body></html>"""
    return Response(html, mimetype="text/html")


@b2_test_bp.route("/share/test/image", methods=["GET"])
def share_test_image():
    cfg, missing = _b2_config()
    if missing:
        return jsonify({"ok": False, "step": "environment", "missing": missing}), 500
    try:
        obj = _client(cfg).get_object(Bucket=cfg["bucket_name"], Key=TEST_IMAGE_KEY)
        return Response(obj["Body"].read(), mimetype=obj.get("ContentType") or "image/png", headers={"Cache-Control": "private, max-age=60"})
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = exc.response.get("Error", {}).get("Code")
        if status == 404 or code in ("404", "NoSuchKey", "NotFound"):
            return jsonify({"ok": False, "error": "Test image not found in B2", "object_key": TEST_IMAGE_KEY}), 404
        return jsonify({"ok": False, "error_type": type(exc).__name__, "error": str(exc)}), 500


_order_cloud_initialized = False


def _render_order_enabled():
    """Global temporary gate for standalone ORDER clients.

    Render owns this switch. Missing/blank/unknown values are deliberately treated as
    disabled. This is not a security credential; per-client authentication can be
    layered on later without changing the public-share API contract.
    """
    raw = str(os.environ.get("ORDER") or "").strip().lower()
    return raw in {"1", "true", "yes", "on", "y"}


def _order_cloud_auth_source():
    """Authorize ORDER cloud calls only through Render's global ORDER switch.

    Temporary simple mode requested by the owner: no client API key, no CN/CL split.
    Every protected request reaches this function, so changing ORDER on Render takes
    effect on the next request even when a local ORDER app stays open for days.
    Missing/blank/unknown ORDER values are treated as disabled.
    """
    if _render_order_enabled():
        return "ORDER", None
    return None, (jsonify({
        "ok": False,
        "error": "ORDER WEB sharing is disabled by Render",
        "code": "ORDER_DISABLED",
    }), 403)


@b2_test_bp.route("/api/order-cloud/order-access", methods=["GET"])
def order_cloud_order_access():
    """Expose only the non-secret global standalone ORDER gate state."""
    enabled = _render_order_enabled()
    response = jsonify({"ok": True, "enabled": enabled, "order": enabled})
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


def _ensure_order_cloud_tables():
    global _order_cloud_initialized
    if not _order_cloud_initialized:
        from services.order_cloud_service import init_order_cloud_tables
        from services.order_cloud_asset_service import init_order_cloud_asset_table
        init_order_cloud_tables()
        init_order_cloud_asset_table()
        _order_cloud_initialized = True


@b2_test_bp.route("/api/order-cloud/health", methods=["GET"])
def order_cloud_health():
    try:
        _ensure_order_cloud_tables()
        import tidb_integrity
        from tidb_targets import selected_target, target_configured, mirror_enabled
        integrity = tidb_integrity.snapshot()
        return jsonify({"ok": True, "service": "order-cloud", "phase": 4, "assets": "direct-b2-batch-with-prebuilt-thumbnails",
                        "tidb": {"selected_target": selected_target(), "mirror_enabled": mirror_enabled(),
                                 "configured_targets": [target for target in ('TIDB1','TIDB2') if target_configured(target)],
                                 "state": integrity.get('state'), "verified": integrity.get('verified'),
                                 "checked_at_epoch": integrity.get('checked_at_epoch')}})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/sync/order", methods=["POST"])
def order_cloud_sync_order():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import sync_order
        payload = request.get_json(silent=True) or {}
        result = sync_order(payload, source_site=source_site)
        try:
            from services.order_public_share_fast import invalidate_customer_space_cache
            invalidate_customer_space_cache(payload.get("customer_key") or payload.get("customer_name"))
        except Exception:
            pass
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/sync/owners-batch", methods=["POST"])
def order_cloud_sync_owners_batch():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        body = request.get_json(silent=True) or {}
        orders = body.get("orders") or []
        from services.order_cloud_asset_service import ensure_order_owners_batch
        result = ensure_order_owners_batch(orders, source_site=source_site)
        try:
            from services.order_customer_share_snapshot import queue_snapshot_refresh
            from services.order_public_share_fast import invalidate_customer_space_cache
            for customer_key in result.get("customer_keys") or []:
                queue_snapshot_refresh(customer_key)
                invalidate_customer_space_cache(customer_key)
        except Exception as exc:
            print(f"[WARN] ORDER owner batch snapshot/cache refresh deferred: {type(exc).__name__}: {exc}")
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/sync/logistics-batch", methods=["POST"])
def order_cloud_sync_logistics_batch():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        body = request.get_json(silent=True) or {}
        orders = body.get("orders") or []
        from services.order_cloud_service import sync_logistics_batch
        expected = body.get("target")
        if expected is not None and not __import__("tidb_targets").valid_target(expected):
            raise ValueError("invalid TiDB target")
        result = sync_logistics_batch(orders, source_site=source_site, expected_target=expected)
        for customer_key in result.get("customer_keys") or []:
            try:
                from services.order_public_share_fast import invalidate_customer_space_cache
                invalidate_customer_space_cache(customer_key)
            except Exception:
                pass
            try:
                from services.order_share_render_cache import invalidate_customer_html_cache
                invalidate_customer_html_cache(customer_key)
            except Exception:
                pass
            try:
                from services.order_customer_share_snapshot import queue_snapshot_refresh
                queue_snapshot_refresh(customer_key, delay=0.05)
            except Exception as exc:
                print(f"[WARN] ORDER logistics snapshot refresh deferred: {type(exc).__name__}: {exc}")
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/debug/order/<path:order_number>", methods=["GET"])
def order_cloud_debug_order(order_number):
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import get_order
        result = get_order(order_number)
        if result is None:
            return jsonify({"ok": False, "error": "not found"}), 404
        return jsonify({"ok": True, "order": result})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/debug/customer/<path:customer_key>", methods=["GET"])
def order_cloud_debug_customer(customer_key):
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import get_customer_space
        from services.order_cloud_asset_service import attach_assets_to_space
        result = get_customer_space(customer_key, include_cancelled=False)
        if result is None:
            return jsonify({"ok": False, "error": "not found"}), 404
        return jsonify({"ok": True, "space": attach_assets_to_space(result)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# The multi-B2 extension modules register backend-health, direct-presign,
# direct-register and WAN repair routes on this blueprint. Keeping a second set
# here makes Flask reject the blueprint during Render startup.


@b2_test_bp.route("/api/order-cloud/assets/check", methods=["POST"])
def order_cloud_asset_check():
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import check_image_hash
        payload = request.get_json(silent=True) or {}
        return jsonify({"ok": True, "result": check_image_hash(payload.get("sha256"), payload.get("content_type"))})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/assets/check-batch", methods=["POST"])
def order_cloud_asset_check_batch():
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import check_image_hash_batch
        payload = request.get_json(silent=True) or {}
        return jsonify({"ok": True, **check_image_hash_batch(payload.get("items"))})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/assets/visibility-batch", methods=["POST"])
def order_cloud_asset_visibility_batch():
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    # ORDER=1 is a feature flag, never authorization to mutate customer media.
    import hmac
    from services.order_desktop_grant import authorized
    secret = str(os.environ.get("ORDER_SYNC_CHECKPOINT_KEY") or "").strip()
    supplied = str(request.headers.get("X-Order-Checkpoint-Key") or "")
    if not (authorized("replicas:verify-repair") or
            (len(secret) >= 24 and hmac.compare_digest(secret, supplied))):
        return jsonify({"ok": False, "error": "asset visibility authorization required"}), 401
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import set_asset_visibility_batch
        payload = request.get_json(silent=True) or {}
        result = set_asset_visibility_batch(
            payload.get("customer_key"), payload.get("items"), payload.get("target"))
        customer_key = str(payload.get("customer_key") or "").strip()
        from services.order_public_share_fast import invalidate_asset_cache, invalidate_customer_space_cache
        invalidate_asset_cache(result.get("asset_keys") or [])
        invalidate_customer_space_cache(customer_key)
        # No B2 I/O: only caches for a changed customer are invalidated.
        from services.order_share_direct_cover_cache import _drop_customer
        from services.order_share_render_cache import invalidate_customer_html_cache
        from services.order_customer_share_snapshot import queue_snapshot_refresh
        _drop_customer(customer_key)
        invalidate_customer_html_cache(customer_key)
        queue_snapshot_refresh(customer_key, delay=0.1)
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/assets/register", methods=["POST"])
def order_cloud_asset_register():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import register_existing_image
        payload = request.get_json(silent=True) or {}
        result = register_existing_image(payload.get("order_number"), payload.get("workflow_key"), payload.get("sha256"), payload.get("content_type"), source_site=source_site)
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/assets/upload", methods=["POST"])
def order_cloud_asset_upload():
    # Hard-disabled legacy proxy path. ORDER image bytes must travel PC -> B2 only.
    return jsonify({
        "ok": False,
        "error": "Render image proxy upload is disabled; use direct-presign/direct-B2",
        "render_receives_image_bytes": False,
    }), 410


@b2_test_bp.route("/api/order-cloud/share/create", methods=["POST"])
def order_cloud_create_share():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import create_live_share
        payload = request.get_json(silent=True) or {}
        result = create_live_share(
            payload.get("customer_key"),
            source_site=source_site,
            expires_hours=payload.get("expires_hours", 24),
            permanent=bool(payload.get("permanent", False)),
            history_scope=payload.get("history_scope", "current"),
            include_cancelled=False,
            status_filter_mode=payload.get("status_filter_mode", "simple"),
            show_pdf_pages=bool(payload.get("show_pdf_pages", True)),
            allow_report_pdf_download=bool(payload.get("allow_report_pdf_download", False)),
            show_images=bool(payload.get("show_images", True)),
        )
        token = result.pop("token")
        expires_at = result.get("expires_at")
        result["expires_at"] = expires_at.isoformat() if expires_at else None
        result["share_url"] = request.host_url.rstrip("/") + "/share/" + token
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/share/revoke", methods=["POST"])
def order_cloud_revoke_share():
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import revoke_live_share
        changed = revoke_live_share((request.get_json(silent=True) or {}).get("token"))
        return jsonify({"ok": True, "revoked": changed})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


def _resolve_public_share_or_response(token):
    from services.order_cloud_service import resolve_live_share
    share, state = resolve_live_share(token)
    if state == "not_found":
        return None, Response("Enlace no encontrado.", status=404, mimetype="text/plain")
    if state == "expired":
        return None, Response("Este enlace ha expirado.", status=410, mimetype="text/plain")
    if state == "revoked":
        return None, Response("Este enlace ya no está disponible.", status=410, mimetype="text/plain")
    return share, None


@b2_test_bp.route("/share/<token>", methods=["GET"])
def order_cloud_public_share(token):
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_service import get_customer_space
        from services.order_cloud_asset_service import attach_assets_to_space
        share, error_response = _resolve_public_share_or_response(token)
        if error_response:
            return error_response
        space = get_customer_space(
            share.get("customer_key"),
            history_scope=share.get("history_scope") or "current",
            include_cancelled=False,
        )
        if not space:
            return Response("No hay información disponible.", status=404, mimetype="text/plain")
        attach_assets_to_space(space)
        return render_template("customer_share_live.html", space=space, share=share, share_token=token)
    except Exception:
        return Response("Servicio temporalmente no disponible.", status=503, mimetype="text/plain")


@b2_test_bp.route("/share/<token>/asset/<asset_key>", methods=["GET"])
def order_cloud_public_asset(token, asset_key):
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import get_asset, presign_private_asset_read
        share, error_response = _resolve_public_share_or_response(token)
        if error_response:
            return error_response
        asset = get_asset(asset_key)
        if not asset or asset.get("customer_key") != share.get("customer_key"):
            return Response("Archivo no encontrado.", status=404, mimetype="text/plain")
        signed_url = presign_private_asset_read(asset, expires_seconds=300)
        return redirect(signed_url, code=302)
    except FileNotFoundError:
        return Response("Archivo no encontrado.", status=404, mimetype="text/plain")
    except Exception:
        return Response("Servicio temporalmente no disponible.", status=503, mimetype="text/plain")


@b2_test_bp.route("/api/order-cloud/sync/target", methods=["GET"])
def order_cloud_current_target():
    """DB-free target selector. Never probes the RU-exhausted TiDB."""
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    from tidb_targets import selected_target
    selected = selected_target()
    # AUTO must still be verified through the real orders-delta probe.
    return jsonify({"ok": True, "result": {"target": selected, "database_probe": False}})


@b2_test_bp.route("/api/order-cloud/sync/orders-delta", methods=["POST"])
def order_cloud_sync_orders_delta():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        limit = 16 * 1024 * 1024
        raw = request.stream.read(limit + 1)
        if len(raw) > limit:
            return jsonify({"ok": False, "error": "ORDER request exceeds 16 MiB"}), 413
        encoding = request.headers.get("Content-Encoding", "").lower()
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
                raw = zipped.read(limit + 1)
            if len(raw) > limit:
                return jsonify({"ok": False, "error": "ORDER request exceeds 16 MiB"}), 413
        elif encoding:
            raise ValueError("unsupported Content-Encoding")
        body = json.loads(raw)
        if not isinstance(body, dict) or set(body) not in ({"fingerprints"}, {"orders", "target"}):
            raise ValueError("expected fingerprints or orders with a TiDB target")
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import ensure_order_owners_fast_batch, probe_order_deltas
        if "fingerprints" in body:
            result = probe_order_deltas(body["fingerprints"])
        else:
            target = body["target"]
            if not __import__("tidb_targets").valid_target(target):
                raise ValueError("invalid TiDB target")
            result = ensure_order_owners_fast_batch(body["orders"], source_site, expected_target=target)
        return jsonify({"ok": True, "result": result})
    except (ValueError, OSError, EOFError, zlib.error) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        print(f"[ORDER Delta] {type(exc).__name__}: {exc}", flush=True)
        return jsonify({"ok": False, "error": "ORDER TiDB sync failed"}), 500


@b2_test_bp.route("/api/order-cloud/sync/orders-upsert-only", methods=["POST"])
def order_cloud_sync_orders_upsert_only():
    """V278 shared-customer/manual-all delta: upsert data, never delete old rows.

    This is a dedicated endpoint so existing COMPANY clients keep their old
    delta semantics. No fallback to a deleting endpoint is permitted.
    """
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        limit = 16 * 1024 * 1024
        raw = request.stream.read(limit + 1)
        if len(raw) > limit:
            return jsonify({"ok": False, "error": "ORDER request exceeds 16 MiB"}), 413
        encoding = request.headers.get("Content-Encoding", "").lower()
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
                raw = zipped.read(limit + 1)
            if len(raw) > limit:
                return jsonify({"ok": False, "error": "ORDER request exceeds 16 MiB"}), 413
        elif encoding:
            raise ValueError("unsupported Content-Encoding")
        body = json.loads(raw)
        if not isinstance(body, dict) or set(body) not in ({"fingerprints"}, {"orders", "target"}):
            raise ValueError("expected fingerprints or orders with a TiDB target")
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import (
            ensure_order_owners_fast_batch, fast_refresh_shared_customers, probe_order_deltas,
        )
        if "fingerprints" in body:
            result = probe_order_deltas(body["fingerprints"], include_new=True)
        else:
            target = body["target"]
            if not __import__("tidb_targets").valid_target(target):
                raise ValueError("invalid TiDB target")
            result = ensure_order_owners_fast_batch(
                body["orders"], source_site, expected_target=target, upsert_only=True)
            if result.get("customer_keys"):
                # The rows have committed. Refresh the affected active WEB shares
                # even when there will be no image registration or logistics write.
                try:
                    result["snapshot_refresh"] = fast_refresh_shared_customers(result["customer_keys"])
                except Exception as exc:
                    print(f"[ORDER Upsert Only] snapshot refresh deferred: {type(exc).__name__}", flush=True)
                    result["snapshot_refresh"] = {"queued": 0, "deferred": True}
        return jsonify({"ok": True, "result": result})
    except (ValueError, OSError, EOFError, zlib.error) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        print(f"[ORDER Upsert Only] {type(exc).__name__}: {exc}", flush=True)
        return jsonify({"ok": False, "error": "ORDER TiDB upsert-only sync failed"}), 500


@b2_test_bp.route("/api/order-cloud/sync/orders-fast-batch", methods=["POST"])
def order_cloud_sync_orders_fast_batch():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import ensure_order_owners_fast_batch
        payload = request.get_json(silent=True) or {}
        result = ensure_order_owners_fast_batch(payload.get("orders"), source_site=source_site)
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        print("[ORDER Fast Restore] batch failure: " + type(exc).__name__ + ": " + str(exc), flush=True)
        return jsonify({"ok": False, "error": str(exc)}), 500


@b2_test_bp.route("/api/order-cloud/sync/orders-fast-finish", methods=["POST"])
def order_cloud_sync_orders_fast_finish():
    source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        _ensure_order_cloud_tables()
        from services.order_cloud_asset_service import fast_refresh_shared_customers
        payload = request.get_json(silent=True) or {}
        customers = payload.get("customer_keys") or []
        if not isinstance(customers, list) or len(customers) > 5000:
            raise ValueError("customer_keys must be a list of at most 5000")
        result = fast_refresh_shared_customers(customers)
        return jsonify({"ok": True, "result": result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        print("[ORDER Fast Restore] finalization failure: " + type(exc).__name__ + ": " + str(exc), flush=True)
        return jsonify({"ok": False, "error": str(exc)}), 500



@b2_test_bp.route("/api/order-cloud/sync/orders-index", methods=["POST"])
def order_cloud_sync_orders_index():
    """Bounded read-only index pinned to one TiDB throughout pagination."""
    _source_site, auth_error = _order_cloud_auth_source()
    if auth_error:
        return auth_error
    try:
        from database import get_cursor, get_db_connection, get_db_connection_for_target, get_row_dict
        body = request.get_json(silent=True) or {}
        keys = body.get("customer_keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 200:
            raise ValueError("customer_keys must contain 1..200 values")
        keys = list(dict.fromkeys(str(key or "").strip() for key in keys))
        if any(not key or len(key) > 191 for key in keys):
            raise ValueError("invalid customer_key")
        entity = str(body.get("entity") or "").lower()
        if entity not in ("orders", "assets"):
            raise ValueError("entity must be orders or assets")
        limit = int(body.get("limit") or 2000)
        if not 1 <= limit <= 2000:
            raise ValueError("limit must be 1..2000")
        target = str(body.get("target") or "").upper()
        if target and not __import__("tidb_targets").valid_target(target):
            raise ValueError("invalid TiDB target")
        cursor = body.get("cursor")
        if cursor is not None and (not isinstance(cursor, dict) or cursor.get("entity") != entity
                                  or cursor.get("customer_key") not in keys
                                  or not cursor.get("row_key")):
            raise ValueError("invalid index cursor")
        conn = get_db_connection_for_target(target) if target else get_db_connection()
        try:
            actual = target or str(getattr(conn, "active_target", "") or "").upper()
            if actual not in ("TIDB1", "TIDB2"):
                raise RuntimeError("TiDB target unavailable")
            cur = get_cursor(conn)
            row_key = "order_number" if entity == "orders" else "asset_key"
            table = "cloud_orders" if entity == "orders" else "cloud_assets"
            marks = ",".join("?" for _ in keys)
            params = list(keys)
            where = ""
            if cursor:
                where = f" AND (customer_key>? OR (customer_key=? AND {row_key}>?))"
                params += [cursor["customer_key"], cursor["customer_key"], cursor["row_key"]]
            params.append(limit + 1)
            cur.execute(f"SELECT * FROM {table} WHERE customer_key IN ({marks}){where} "
                        f"ORDER BY customer_key,{row_key} LIMIT ?", tuple(params))
            rows = [get_row_dict(row, cur) or {} for row in cur.fetchall()]
            more = len(rows) > limit
            rows = rows[:limit]
            items = []
            for row in rows:
                if entity == "orders":
                    fp = str(row.get("sync_fingerprint") or "").lower()
                    if len(fp) != 64:
                        fp = "0" * 64  # Force one safe upsert of legacy rows.
                    items.append({"order_number": row["order_number"], "customer_key": row["customer_key"],
                                  "fp": fp, "status": str(row.get("order_status") or ""),
                                  "active": bool(row.get("active", True)), "customer_visible": True})
                else:
                    object_key = str(row.get("object_key") or "")
                    items.append({"asset_key": row["asset_key"], "customer_key": row["customer_key"],
                                  "order_number": row["order_number"], "workflow_key": row.get("workflow_key"),
                                  "asset_type": row.get("asset_type") or "IMAGE",
                                  "sha256": row["sha256"], "object_key": object_key,
                                  "storage_backend": row.get("storage_backend") or "b2_primary",
                                  "content_type": row.get("content_type"), "file_size": row.get("file_size") or 0,
                                  "thumb_object_key": row.get("thumb_object_key"),
                                  "thumb_sha256": row.get("thumb_sha256"),
                                  "thumb_file_size": row.get("thumb_file_size"),
                                  "active": bool(row.get("active", True)),
                                  "customer_visible": bool(row.get("customer_visible", True)),
                                  "public_visible": True, "b2_registered": bool(object_key)})
            next_cursor = ({"entity": entity, "customer_key": rows[-1]["customer_key"],
                            "row_key": rows[-1][row_key]} if more and rows else None)
            return jsonify({"ok": True, "result": {"target": actual, "entity": entity,
                                                     "items": items, "next_cursor": next_cursor}})
        finally:
            conn.close()
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        print(f"[ORDER index] {type(exc).__name__}: {exc}", flush=True)
        return jsonify({"ok": False, "error": "ORDER TiDB index unavailable"}), 503
