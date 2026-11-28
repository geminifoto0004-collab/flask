import copy
import importlib.util
import io
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("directory", Path(__file__).resolve().parents[1] / "services/order_share_directory_b2.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
KEY = b"test-only-master"
H = "a" * 64

def state():
    row = {"token_hash": H, "customer_key": "test", "customer_name": "Test name",
           "customer_active": 1, "status": "active", "created_at": "2026-01-01 00:00:00", "expires_at": None}
    bot = {"bot_key": "order-bot", "bot_username": "test_bot", "plugin_key": "ORDER_SHARES", "enabled": 1,
           "token_encrypted": d.cipher(KEY, legacy=True).encrypt(b"test-bot-token").decode(),
           "webhook_secret": "test-webhook"}
    return {"TIDB1": {"shares": [row], "signing_key": "1"*64, "bots": [bot]},
            "TIDB2": {"shares": [copy.deepcopy(row)], "signing_key": "2"*64, "bots": [copy.deepcopy(bot)]}}

class S3Error(Exception):
    def __init__(self, status, code):
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}, "Error": {"Code": code}}

class FakeB2:
    def __init__(self):
        self.data = None
        self.public = False
        self.puts = 0
    def get_bucket_acl(self, **kw):
        return {"Grants": [{"Grantee": {"Type": "Group" if self.public else "CanonicalUser"}}]}
    def get_object(self, **kw):
        if self.data is None:
            raise S3Error(404, "NoSuchKey")
        return {"Body": io.BytesIO(self.data)}
    def put_object(self, **kw):
        self.puts += 1
        self.data = kw["Body"]

class DirectoryTests(unittest.TestCase):
    def build(self, s=None, preferred="TIDB1"):
        return d.build_registry(s or state(), preferred, KEY, now=1800000000)

    def test_preserve_both_signatures(self):
        a, b = self.build(), self.build(preferred="TIDB2")
        self.assertNotEqual(d.signed_token(a, H), d.signed_token(b, H))
        self.assertTrue(d.verifies_existing_token(a, d.signed_token(b, H)))
        self.assertTrue(d.verifies_existing_token(b, d.signed_token(a, H)))
        self.assertFalse(d.verifies_existing_token(a, d.signed_token(b, H).replace(H, "b"*64)))
    def test_no_new_key(self):
        s = state()
        s["TIDB1"]["signing_key"] = s["TIDB2"]["signing_key"] = None
        with self.assertRaisesRegex(d.DirectoryError, "no_existing_signing_key"):
            self.build(s)
    def test_missing_key_uses_existing(self):
        s = state()
        s["TIDB1"]["signing_key"] = None
        self.assertEqual(self.build(s)["primary_key"], "2"*64)
    def test_missing_target(self):
        s = state()
        del s["TIDB2"]
        with self.assertRaisesRegex(d.DirectoryError, "both_targets_required"):
            self.build(s)
    def test_revocation_conflict(self):
        s = state()
        s["TIDB2"]["shares"][0]["status"] = "revoked"
        with self.assertRaisesRegex(d.DirectoryError, "share_catalog_conflict"):
            self.build(s)
    def test_missing_share(self):
        s = state()
        s["TIDB2"]["shares"] = []
        with self.assertRaisesRegex(d.DirectoryError, "share_catalog_conflict"):
            self.build(s)
    def test_expiry_conflict(self):
        s = state()
        s["TIDB2"]["shares"][0]["expires_at"] = "2027-01-01 00:00:00"
        with self.assertRaisesRegex(d.DirectoryError, "share_catalog_conflict"):
            self.build(s)
    def test_bot_missing_on_one_target(self):
        s = state()
        s["TIDB2"]["bots"] = []
        self.assertEqual(self.build(s)["bot_targets"], ["TIDB1"])
    def test_bot_disabled_conflict(self):
        s = state()
        s["TIDB2"]["bots"][0]["enabled"] = 0
        with self.assertRaisesRegex(d.DirectoryError, "bot_configuration_conflict"):
            self.build(s)
    def test_same_bot_different_ciphertext(self):
        s = state()
        s["TIDB2"]["bots"][0]["token_encrypted"] = d.cipher(KEY, legacy=True).encrypt(b"test-bot-token").decode()
        self.assertEqual(self.build(s)["bot_targets"], ["TIDB1","TIDB2"])
    def test_expired_revoked_hidden(self):
        s = state()
        for t in d.TARGETS:
            s[t]["shares"][0]["status"] = "revoked"
        self.assertEqual(d.active_rows(self.build(s), 1800000000), [])
        for t in d.TARGETS:
            s[t]["shares"][0]["status"] = "active"
            s[t]["shares"][0]["expires_at"] = "2026-01-02 00:00:00"
        self.assertEqual(d.active_rows(self.build(s), 1800000000), [])
    def test_encrypted_and_summary_no_values(self):
        a = self.build()
        sealed = d.seal(a, KEY)
        for value in (H, "Test name", "test-bot-token", "test-webhook", "1"*64):
            self.assertNotIn(value.encode(), sealed)
            self.assertNotIn(value, str(d.safe_summary(a)))
        self.assertEqual(d.unseal(sealed, KEY), a)
        with self.assertRaisesRegex(d.DirectoryError, "registry_decrypt_failed"):
            d.unseal(sealed, b"wrong-key")
    def test_initialize_once(self):
        b = FakeB2()
        a = self.build()
        with self.assertRaisesRegex(d.DirectoryError, "exclusive_maintenance_required"):
            d.initialize_registry(b, "bucket", a, KEY)
        d.initialize_registry(b, "bucket", a, KEY, exclusive_maintenance=True)
        self.assertEqual(d.read_registry(b, "bucket", KEY), a)
        with self.assertRaisesRegex(d.DirectoryError, "registry_already_exists"):
            d.initialize_registry(b, "bucket", a, KEY, exclusive_maintenance=True)
        self.assertEqual(b.puts, 1)
    def test_public_bucket_refused(self):
        b = FakeB2()
        b.public = True
        with self.assertRaisesRegex(d.DirectoryError, "bucket_not_confirmed_private"):
            d.initialize_registry(b, "bucket", self.build(), KEY, exclusive_maintenance=True)
        self.assertEqual(b.puts, 0)
    def test_forbidden_not_missing(self):
        b = FakeB2()
        def forbidden(**kw):
            raise S3Error(403, "AccessDenied")
        b.get_object = forbidden
        with self.assertRaisesRegex(d.DirectoryError, "registry_read_failed"):
            d.initialize_registry(b, "bucket", self.build(), KEY, exclusive_maintenance=True)
        self.assertEqual(b.puts, 0)


class PreflightTests(unittest.TestCase):
    def test_report_redacts_and_only_reads(self):
        import sys
        import types
        from unittest.mock import patch
        s = state()
        tidb = types.ModuleType("tidb_targets")
        tidb.preferred_target = lambda: "TIDB1"
        tidb.target_configured = lambda _: True
        asset = types.ModuleType("services.order_cloud_asset_service")
        b = FakeB2()
        asset._backend_client = lambda _: (b, {"bucket_name": "test"})
        services = types.ModuleType("services")
        services.__path__ = []
        with patch.dict(sys.modules, {"tidb_targets": tidb, "services": services,
                                      "services.order_cloud_asset_service": asset}), \
             patch.dict("os.environ", {"AUTOMATION_MASTER_KEY": KEY.decode()}), \
             patch.object(d, "read_target", side_effect=lambda t: s[t]) as read:
            result = d.preflight_report()
        self.assertTrue(result["ready"])
        self.assertTrue(result["signing_keys_differ"])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(b.puts, 0)
        for value in (H, "Test name", "test-bot-token", "test-webhook", "1"*64):
            self.assertNotIn(value, str(result))

    def test_report_conflict_is_not_ready(self):
        import sys
        import types
        from unittest.mock import patch
        s = state()
        s["TIDB2"]["shares"][0]["status"] = "revoked"
        tidb = types.ModuleType("tidb_targets")
        tidb.preferred_target = lambda: "TIDB1"
        tidb.target_configured = lambda _: True
        asset = types.ModuleType("services.order_cloud_asset_service")
        b = FakeB2()
        asset._backend_client = lambda _: (b, {"bucket_name": "test"})
        services = types.ModuleType("services")
        services.__path__ = []
        with patch.dict(sys.modules, {"tidb_targets": tidb, "services": services,
                                      "services.order_cloud_asset_service": asset}), \
             patch.dict("os.environ", {"AUTOMATION_MASTER_KEY": KEY.decode()}), \
             patch.object(d, "read_target", side_effect=lambda t: s[t]):
            result = d.preflight_report()
        self.assertFalse(result["ready"])
        self.assertEqual(result["catalog"], "share_catalog_conflict")
        self.assertEqual(result["share_comparison"]["different"], 1)
        self.assertEqual(b.puts, 0)

    def test_route_admin_gate_and_no_store(self):
        import ast
        import sys
        import types
        from flask import Flask, jsonify, make_response
        from unittest.mock import Mock, patch
        p = Path(__file__).resolve().parents[1] / "services/order_share_admin_runtime_patch.py"
        node = next(n for n in ast.parse(p.read_text()).body if isinstance(n, ast.FunctionDef)
                    and n.name == "_cloud_share_directory_preflight")
        node.decorator_list = []
        check = Mock(return_value=False)
        report = Mock(return_value={"ready": False})
        module = types.ModuleType("services.order_share_directory_b2")
        module.preflight_report = report
        ns = {"_cloud_admin_allowed": check, "jsonify": jsonify, "make_response": make_response}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "route", "exec"), ns)
        app = Flask(__name__)
        app.add_url_rule("/check", view_func=ns[node.name])
        with patch.dict(sys.modules, {"services.order_share_directory_b2": module}):
            response = app.test_client().get("/check")
            self.assertEqual(response.status_code, 403)
            report.assert_not_called()
            check.return_value = True
            response = app.test_client().get("/check")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.json["result"], {"ready": False})
            report.assert_called_once()
