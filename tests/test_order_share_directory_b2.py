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
