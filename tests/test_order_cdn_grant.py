"""Isolated CDN grant and multi-slot routing tests; no real DB, B2 or credentials."""
import ast
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
def module(name,path):
    spec=importlib.util.spec_from_file_location(name, ROOT/path)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
grant=module("order_cdn_grant", "services/order_cdn_grant.py")
slots=module("b2_targets", "b2_targets.py")
SECRET="test-only-shared-key-not-a-production-secret-123"
ORIGIN="https://s3.us-east-005.backblazeb2.com/test-bucket/object.jpg?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=test&X-Amz-Signature="+"a"*64
ASSET=dict(customer_key="C",sha256="b"*64,thumb_sha256="c"*64,
           thumb_object_key="order-cloud/thumbs/c.jpg",file_size=200,thumb_file_size=100)

def unpack(url):
    encoded,signature=url.rsplit("/",1)[1].split(".")
    data=json.loads(base64.urlsafe_b64decode(encoded+"="*(-len(encoded)%4)))
    expected=base64.urlsafe_b64encode(hmac.new(SECRET.encode(),encoded.encode(),hashlib.sha256).digest()).rstrip(b"=").decode()
    assert hmac.compare_digest(signature,expected)
    return data

class GrantTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,dict(ORDER_CDN_V2_ENABLED="1",ORDER_CDN_GRANT_KEY=SECRET,
                                     ORDER_CDN_BASE_URL="https://images.example.test"),clear=True)
        env.start();self.addCleanup(env.stop)
    def test_both_renditions_are_signed_with_distinct_byte_hash(self):
        full=unpack(grant.grant_url(ASSET,ORIGIN))
        thumb=unpack(grant.grant_url(ASSET,ORIGIN,kind="thumb"))
        self.assertEqual((full["sha"],thumb["sha"]),("b"*64,"c"*64))
        self.assertEqual(full["scope"],thumb["scope"])
        self.assertEqual(thumb["kind"],"thumb")
        self.assertEqual(full["origin"],ORIGIN)
        self.assertNotIn("customer_key",full)
        self.assertLessEqual(full["exp"],int(time.time())+600)
    def test_four_existing_combinations_and_future_slot_have_same_content_identity(self):
        identities=[]
        for db in ("TIDB1","TIDB2","TIDB3"):
            for backend in ("b2_primary","b2_secondary","b2_3"):
                with patch.dict(os.environ,dict(DB_TARGET=db,ORDER_B2_ACTIVE_ONLY="1",ORDER_B2_PREFERRED_BACKEND=backend)):
                    chosen=slots.recorded_backend(backend)
                    origin=ORIGIN.replace("test-bucket",chosen.replace("_","-"))
                    data=unpack(grant.grant_url(dict(ASSET,storage_backend=chosen),origin))
                    identities.append((data["scope"],data["sha"],data["kind"]))
                    self.assertEqual(data["origin"],origin)
                    self.assertEqual(slots.operation_backends(),(chosen,))
                    with self.assertRaises(ValueError):
                        slots.recorded_backend("b2_4")
        self.assertEqual(len(set(identities)),1)
    def test_no_grant_without_key_or_feature_flag(self):
        for env in ({"ORDER_CDN_V2_ENABLED":"0"},{"ORDER_CDN_GRANT_KEY":""}):
            with patch.dict(os.environ,env):
                self.assertIsNone(grant.grant_url(ASSET,ORIGIN))
    def test_legacy_missing_metadata_does_not_claim_verified_identity(self):
        for asset in ({},dict(ASSET,thumb_sha256=""),dict(ASSET,thumb_file_size=17*1024*1024)):
            self.assertIsNone(grant.grant_url(asset,ORIGIN,kind="thumb"))
        self.assertIsNone(grant.grant_url(ASSET,"https://evil.example.test/a"))
    def test_customer_scope_differs(self):
        a=unpack(grant.grant_url(ASSET,ORIGIN))
        b=unpack(grant.grant_url(dict(ASSET,customer_key="D"),ORIGIN))
        self.assertNotEqual(a["scope"],b["scope"])
    def test_grant_lifetime_is_bounded(self):
        d=unpack(grant.grant_url(ASSET,ORIGIN,seconds=3600))
        self.assertLessEqual(d["exp"],int(time.time())+600)

if __name__=="__main__":unittest.main()
