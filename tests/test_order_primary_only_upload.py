"""Offline policy tests against the real function bodies, no B2/TiDB I/O."""
import ast
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "services"
P, S = "b2_primary", "b2_secondary"

def load(file, names, scope):
    # Load the actual canonical registry used by production functions.
    import b2_targets
    scope.setdefault("slots", b2_targets)
    tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), file, "exec"), scope)
    return scope

class PrimaryOnly(unittest.TestCase):
    def test_new_customer_no_hash(self):
        scope = load("order_cloud_customer_storage.py", ["_derive_assignment"], {
            "PRIMARY": P, "SECONDARY": S, "existing_distribution": lambda c: {},
            "_hash_backend": Mock(side_effect=AssertionError("must not hash new customer")),
        })
        self.assertEqual(scope["_derive_assignment"]("ALDAIR SANTOS"), (P, "primary_only_new_images"))

    def test_legacy_majority_preserved(self):
        scope = load("order_cloud_customer_storage.py", ["_derive_assignment"], {
            "PRIMARY": P, "existing_distribution": lambda c: {S: {"bytes": 20, "count": 2}},
            "_hash_backend": lambda c: P,
        })
        self.assertEqual(scope["_derive_assignment"]("old"), (S, "existing_majority"))

    def test_new_image_backend(self):
        for configured in (True, False):
            scope = load("order_cloud_customer_storage.py", ["new_image_backend"], {
                "PRIMARY": P, "backend_ready": lambda b: b == S or configured,
            })
            if configured:
                self.assertEqual(scope["new_image_backend"](), P)
            else:
                with self.assertRaises(RuntimeError):
                    scope["new_image_backend"]()

    def test_old_pending_secondary_registration_allowed(self):
        scope = load("order_cloud_customer_storage.py", ["_validate_canonical_registration"], {"PRIMARY": P})
        fn = scope["_validate_canonical_registration"]
        fn(S, "key", {"object_key": "key", "storage_backend": S}, None)
        fn(S, "key", None, {"object_key": "key", "storage_backend": S})
        fn(P, "key", None, None)
        for backend, key, intent in [(S, "key", None), (P, "key", {"object_key": "key", "storage_backend": S}),
                                      (S, "other", {"object_key": "key", "storage_backend": S})]:
            with self.assertRaises(ValueError):
                fn(backend, key, intent, None)

    def test_batch_ignores_avoid_primary(self):
        scope = load("order_cloud_direct_multi_b2.py", ["_choose_upload_backend"], {
            "PRIMARY": P, "SECONDARY": S, "backend_ready": lambda b: True,
        })
        self.assertEqual(scope["_choose_upload_backend"](P)[0], P)
        scope["backend_ready"] = lambda b: b == S
        with self.assertRaises(RuntimeError):
            scope["_choose_upload_backend"](P)

    def batch(self, *, existing=None, variant="image", requested=None, ready=True, probe_error=None):
        signer = Mock(return_value="fake-presigned")
        scope = load("order_cloud_direct_multi_b2.py", ["_choose_upload_backend", "_direct_presign_result"], {
            "PRIMARY": P, "SECONDARY": S, "_ALLOWED_BACKENDS": {P,S},
            "backend_ready": lambda b: b == S or ready, "_presigned_put": signer,
            "_validate_sha256": lambda x: x, "_validate_content_type": lambda x: x,
            "_resolve_owner": lambda o,w,conn=None: (o,"customer",w),
            "_existing_asset": lambda *a,**kw: existing,
            "_b2_existing_object": Mock(side_effect=probe_error, return_value=None),
            "_scoped_object_key": lambda *a: "scoped", "_object_key": lambda *a:"legacy",
            "_thumb_object_key": lambda *a: "thumb", "_customer_namespace":lambda *a:"namespace",
            "_LEGACY_MAX_BYTES":15000000, "_NEW_IMAGE_MAX_BYTES":1000000,
        })
        payload = {"order_number":"1","sha256":"a"*64,"content_type":"image/jpeg","file_size":100,
                   "variant":variant,"skip_existing_probe":True,"avoid_backend":P,"asset_sha256":"a"*64}
        if requested:
            payload["storage_backend"]=requested
        multi = types.ModuleType("services.order_cloud_multi_b2")
        multi.storage_backend_for_sha = lambda sha: S
        storage = types.ModuleType("services.order_cloud_customer_storage")
        storage.stable_object_key = lambda *a: "stable"
        storage.find_customer_sha_asset = lambda *a: None
        with patch.dict(sys.modules, {"services":types.ModuleType("services"),"services.order_cloud_multi_b2":multi,"services.order_cloud_customer_storage":storage}):
            result = scope["_direct_presign_result"](payload,selected_backend=S)
        return result,signer

    def test_batch_new_image_primary_even_stale_selection(self):
        result, signer = self.batch()
        self.assertEqual(result["storage_backend"], P)
        self.assertEqual(signer.call_args.args[0], P)

    def test_batch_no_secondary_on_primary_unconfigured(self):
        with self.assertRaises(RuntimeError):
            self.batch(ready=False)

    def test_batch_unknown_b2_never_signs(self):
        with self.assertRaisesRegex(RuntimeError, "existence unknown"):
            self.batch(probe_error=RuntimeError("403"))

    def test_batch_existing_secondary_unchanged(self):
        result, signer = self.batch(existing={"object_key":"existing","storage_backend":S})
        self.assertTrue(result["exists"])
        self.assertEqual(result["storage_backend"], S)
        signer.assert_not_called()

    def test_old_thumb_stays_with_web(self):
        result, signer = self.batch(variant="thumb",requested=S)
        self.assertEqual(result["storage_backend"], S)
        result, signer = self.batch(variant="thumb")
        self.assertEqual(result["storage_backend"], S)
        result, signer = self.batch(variant="thumb",requested=P)
        self.assertEqual(result["storage_backend"], P)

    def test_proxy_failure_no_secondary_retry(self):
        put = Mock(side_effect=RuntimeError("simulated PUT failed"))
        scope = load("order_cloud_multi_b2_auto.py", ["put_auto"], {
            "PRIMARY":P,"SECONDARY":S,"backend_ready":lambda b:True,"put_to_backend":put,
        })
        with self.assertRaises(RuntimeError):
            scope["put_auto"]("key",b"test","image/jpeg")
        self.assertEqual(put.call_count,1)
        self.assertEqual(put.call_args.args[0],P)

    def test_legacy_fast_signer_primary(self):
        svc=types.SimpleNamespace(_backend_config=lambda b,required=False:{"configured":b==P})
        scope=load("order_cloud_fast_path_patch.py",["_configured_backend"],{})
        self.assertEqual(scope["_configured_backend"](svc,P)[0],P)
        svc._backend_config=lambda b,required=False:{"configured":b==S}
        with self.assertRaises(RuntimeError):
            scope["_configured_backend"](svc,P)

    def test_legacy_asset_selector_primary(self):
        scope=load("order_cloud_asset_service.py",["_select_backend"],{
            "_backend_config":lambda b,required=False:{"configured":b==P}})
        self.assertEqual(scope["_select_backend"](P)[0],P)

if __name__ == "__main__":
    unittest.main()
