"""Explicit single-slot B2 selection, no live B2 traffic."""
import ast
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import b2_targets as slots

# Load the real dependency without starting Flask or importing the services package.
_spec=importlib.util.spec_from_file_location('services.order_cdn_grant',ROOT/'services/order_cdn_grant.py')
_grant=importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_grant)

def load(path,name,env):
    node=next(n for n in ast.parse((ROOT/path).read_text(encoding="utf8")).body
              if isinstance(n,ast.FunctionDef) and n.name==name)
    exec(compile(ast.Module(body=[node],type_ignores=[]),path,"exec"),env)
    return env[name]

class B2SlotTests(unittest.TestCase):
    def setUp(self):
        dependency=patch.dict(sys.modules,{'services.order_cdn_grant':_grant})
        dependency.start();self.addCleanup(dependency.stop)
        self.ctx=patch.dict(os.environ,{
            "ORDER_B2_ACTIVE_ONLY":"1","ORDER_B2_PREFERRED_BACKEND":"b2_3",
            "B2_3_KEY_ID":"newkey","B2_3_APPLICATION_KEY":"newsecret",
            "B2_3_BUCKET_NAME":"newbucket","B2_3_ENDPOINT":"https://new.example",
            "B2_KEY_ID":"oldkey","B2_APPLICATION_KEY":"oldsecret",
            "B2_BUCKET_NAME":"oldbucket","B2_ENDPOINT":"https://old.example",
        },clear=True);self.ctx.start();self.addCleanup(self.ctx.stop)
    def test_explicit_config_no_old_credentials(self):
        self.assertEqual(slots.operation_backends(),("b2_3",))
        self.assertEqual(slots.new_write_backend(),"b2_3")
        self.assertEqual(slots.config("b2_3",required=True)["bucket_name"],"newbucket")
        self.assertFalse(slots.config("b2_primary")["configured"])
        with self.assertRaises(ValueError):slots.config("b2_primary",required=True)
        del os.environ["B2_3_KEY_ID"]
        with self.assertRaises(RuntimeError):slots.config("b2_3",required=True)
    def test_new_slot_requires_explicit_mode(self):
        os.environ["ORDER_B2_ACTIVE_ONLY"]="0"
        with self.assertRaises(ValueError):slots.selected_backend()
    def test_unknown_or_inactive_read_not_redirected(self):
        for backend in ("b2_primary","b2_secondary","unknown",None):
            with self.assertRaises(ValueError):slots.recorded_backend(backend)
        self.assertEqual(slots.recorded_backend("b2_3",failover=True),"b2_3")
    def test_legacy_primary_write_and_secondary_read(self):
        os.environ["ORDER_B2_ACTIVE_ONLY"]="0"
        os.environ["ORDER_B2_PREFERRED_BACKEND"]="b2_secondary"
        self.assertEqual(slots.new_write_backend(),"b2_primary")
        self.assertEqual(slots.operation_backends(),slots.LEGACY)
        self.assertEqual(slots.recorded_backend("b2_primary",failover=True),"b2_secondary")
    def test_direct_upload_selects_new_slot(self):
        calls=[]
        fn=load("services/order_cloud_direct_multi_b2.py","_choose_upload_backend",
                dict(slots=slots,backend_ready=lambda b:calls.append(b) or True))
        self.assertEqual(fn()[0],"b2_3")
        self.assertEqual(calls,["b2_3"])
    def test_config_owner_used_by_both_adapters(self):
        for path,name in [("services/order_cloud_asset_service.py","_backend_config"),
                          ("services/order_cloud_multi_b2.py","config_for_backend")]:
            fn=load(path,name,dict(slots=slots))
            self.assertEqual(fn("b2_3",required=True)["endpoint"],"https://new.example")
    def test_health_never_probes_old_bucket(self):
        calls=[]
        fn=load("services/order_cloud_multi_b2_auto.py","select_readable_backend",
                dict(slots=slots,PRIMARY=slots.PRIMARY,SECONDARY=slots.SECONDARY,
                     probe_backend_class_b=lambda b,force:calls.append(b) or {"class_b_ok":False,"status":"blocked"}))
        with self.assertRaises(RuntimeError):fn(True)
        self.assertEqual(calls,["b2_3"])
    def test_image_sign_rejects_old_reference_before_client(self):
        calls=[]
        fn=load("services/order_cloud_multi_b2_public.py","_signed_get",
            dict(slots=slots,has_request_context=lambda:False,
                 _cdn_asset_url=lambda a:None,
                 _cached_client=lambda b:calls.append(b) or (
                    SimpleNamespace(generate_presigned_url=lambda *a,**k:"https://new.example/?X-Amz-Algorithm=AWS4-HMAC-SHA256"),
                    {"bucket_name":"newbucket"})))
        with self.assertRaises(ValueError):fn({"storage_backend":"b2_primary","object_key":"old"})
        self.assertEqual(calls,[])
        self.assertEqual(fn({"storage_backend":"b2_3","object_key":"new"})[1],"b2_3")
        self.assertEqual(calls,["b2_3"])
    def test_thumbnail_signs_same_selected_backend(self):
        calls=[]
        fn=load("services/order_share_thumb_metadata_patch.py","signed_thumb_get",
            dict(slots=slots,has_request_context=lambda:False,
                _media=SimpleNamespace(_cdn_asset_url=lambda a:None,
                _cached_client=lambda b:calls.append(b) or (
                    SimpleNamespace(generate_presigned_url=lambda *a,**k:"https://new.example/?X-Amz-Algorithm=AWS4-HMAC-SHA256"),
                    {"bucket_name":"newbucket"}))))
        asset={"thumb_object_key":"order-cloud/thumbs/new.jpg","storage_backend":"b2_3"}
        self.assertEqual(fn(asset)[1],"b2_3")
        with self.assertRaises(ValueError):fn(dict(asset,storage_backend="b2_primary"))
        self.assertEqual(calls,["b2_3"])

if __name__=="__main__":unittest.main()
