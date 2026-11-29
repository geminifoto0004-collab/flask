"""Offline migration tests; no B2, Flask application or TiDB connection."""
import copy
import hashlib
import importlib.util
import io
from pathlib import Path
import unittest
from unittest.mock import Mock

spec = importlib.util.spec_from_file_location("migration", Path(__file__).resolve().parents[1] / "services/order_b2_primary_migration.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
DATA = b"synthetic image"
SHA = hashlib.sha256(DATA).hexdigest()
KEY = "customers/c_test/assets/" + SHA + ".jpg"
P, S = m.PRIMARY, m.SECONDARY

class Missing(Exception):
    pass

class FakeClient:
    def __init__(self, objects=None, fail_put=False):
        self.objects = dict(objects or {})
        self.fail_put = fail_put
        self.puts = 0
        self.gets = 0
    def get_object(self, Bucket, Key):
        self.gets += 1
        if Key not in self.objects:
            raise Missing()
        return {"Body":io.BytesIO(self.objects[Key])}
    def put_object(self, Bucket, Key, Body, ContentType, IfNoneMatch):
        self.puts += 1
        assert IfNoneMatch == "*"
        assert Key not in self.objects
        if self.fail_put:
            raise RuntimeError("unsupported conditional write")
        self.objects[Key] = Body

def row(backend=S):
    result = dict.fromkeys(m.FIELDS)
    result.update(asset_key="asset",customer_key="client",order_number="order",
                  sha256=SHA,object_key=KEY,content_type="image/jpeg",file_size=len(DATA),
                  customer_visible=True,storage_backend=backend)
    return result

def state():
    return {"TIDB1":[row()], "TIDB2":[row()]}

def cfg(client, name):
    return client, {"bucket_name":name}

def image_spec(row=None):
    return [(KEY,"image/jpeg",SHA,len(DATA),100)]

class MigrationTests(unittest.TestCase):
    def test_preview_requires_matching_two_catalogs(self):
        s=state()
        self.assertEqual(m.plan_from_rows("client",s)["remaining"],1)
        s["TIDB2"][0]["sha256"]="b"*64
        with self.assertRaisesRegex(m.MigrationError,"metadata_conflict"):
            m.plan_from_rows("client",s)
        s["TIDB2"]=[]
        with self.assertRaisesRegex(m.MigrationError,"catalog_conflict"):
            m.plan_from_rows("client",s)

    def test_partial_pointer_switch_can_be_resumed(self):
        s=state()
        s["TIDB1"][0]["storage_backend"]=P
        self.assertEqual(m.plan_from_rows("client",s)["remaining"],1)
        s["TIDB2"][0]["storage_backend"]=P
        self.assertEqual(m.plan_from_rows("client",s)["remaining"],0)

    def test_verified_copy_keeps_source(self):
        a,b=FakeClient(),FakeClient({KEY:DATA})
        result=m.ensure_primary(cfg(a,P),cfg(b,S),image_spec()[0],lambda e:isinstance(e,Missing))
        self.assertEqual(result,"copied_or_concurrent_verified")
        self.assertEqual(a.objects[KEY],DATA)
        self.assertEqual(b.objects[KEY],DATA)
        self.assertEqual(a.puts,1)
        self.assertEqual(a.gets,2)

    def test_existing_primary_never_reads_secondary_or_writes(self):
        a,b=FakeClient({KEY:DATA}),FakeClient()
        self.assertEqual(m.ensure_primary(cfg(a,P),cfg(b,S),image_spec()[0],lambda e:isinstance(e,Missing)),
                         "reused_verified")
        self.assertEqual(a.puts,0)
        self.assertEqual(b.gets,0)

    def test_conflicting_primary_never_overwrites(self):
        a,b=FakeClient({KEY:b"wrong"}),FakeClient({KEY:DATA})
        with self.assertRaisesRegex(m.MigrationError,"mismatch"):
            m.ensure_primary(cfg(a,P),cfg(b,S),image_spec()[0],lambda e:isinstance(e,Missing))
        self.assertEqual(a.puts,0)

    def test_source_missing_and_read_error_never_put(self):
        for forbidden in (False, True):
            a,b=FakeClient(),FakeClient()
            if forbidden:
                b.get_object=Mock(side_effect=PermissionError("403"))
            with self.assertRaises(m.MigrationError):
                m.ensure_primary(cfg(a,P),cfg(b,S),image_spec()[0],lambda e:isinstance(e,Missing))
            self.assertEqual(a.puts,0)

    def run_one(self, a,b, switch, preview=None, specs=image_spec):
        s=state()
        preview=preview or (lambda c:m.plan_from_rows(c,s))
        return m.execute_one("client",preview("client")["plan_id"],preview_fn=preview,
                switch_fn=switch,specs_fn=specs,clients_fn=lambda backend:cfg(a if backend==P else b,backend),
                is_missing=lambda e:isinstance(e,Missing),refresh_fn=lambda c:None)

    def test_no_index_update_on_failed_put(self):
        a,b=FakeClient(fail_put=True),FakeClient({KEY:DATA})
        switch=Mock()
        with self.assertRaisesRegex(m.MigrationError,"conditional_put"):
            self.run_one(a,b,switch)
        switch.assert_not_called()

    def test_copy_and_readback_before_both_target_updates(self):
        a,b=FakeClient(),FakeClient({KEY:DATA})
        def switch(target,r):
            self.assertEqual(a.objects[KEY],DATA)
            self.assertEqual(b.objects[KEY],DATA)
        fn=Mock(side_effect=switch)
        r=self.run_one(a,b,fn)
        self.assertTrue(r["complete"])
        self.assertEqual([x.args[0] for x in fn.call_args_list],list(m.TARGETS))
        self.assertFalse(r["source_deleted"])

    def test_partial_switch_reports_incomplete_keeps_both_objects(self):
        a,b=FakeClient(),FakeClient({KEY:DATA})
        fn=Mock(side_effect=[None,RuntimeError("db offline")])
        r=self.run_one(a,b,fn)
        self.assertFalse(r["complete"])
        self.assertEqual(r["targets"]["TIDB1"],"confirmed_primary")
        self.assertEqual(r["targets"]["TIDB2"],"not_confirmed")
        self.assertEqual(a.objects[KEY],b.objects[KEY])

    def test_thumbnail_failure_blocks_switch_even_if_web_copied(self):
        a,b=FakeClient(),FakeClient({KEY:DATA})
        fn=Mock()
        specs=lambda r:image_spec()+[("thumb","image/jpeg",None,0,100)]
        with self.assertRaisesRegex(m.MigrationError,"missing"):
            self.run_one(a,b,fn,specs=specs)
        fn.assert_not_called()
        self.assertIn(KEY,b.objects)


    def test_preview_drift_after_copy_blocks_both_indexes(self):
        a,b=FakeClient(),FakeClient({KEY:DATA})
        plan=m.plan_from_rows("client",state())
        preview=Mock(side_effect=[plan,dict(plan,plan_id="changed")])
        fn=Mock()
        with self.assertRaisesRegex(m.MigrationError,"preview_changed_after_copy"):
            m.execute_one("client",plan["plan_id"],preview_fn=preview,
                switch_fn=fn,specs_fn=image_spec,clients_fn=lambda backend:cfg(a if backend==P else b,backend),
                is_missing=lambda e:isinstance(e,Missing))
        fn.assert_not_called()

    def test_thumbnail_without_recorded_digest_requires_matching_source(self):
        a,b=FakeClient({"thumb":b"old"}),FakeClient({"thumb":b"new"})
        with self.assertRaisesRegex(m.MigrationError,"sha_mismatch"):
            m.ensure_primary(cfg(a,P),cfg(b,S),("thumb","image/jpeg",None,0,100),lambda e:isinstance(e,Missing))
        self.assertEqual(a.puts,0)


class AdminRouteTests(unittest.TestCase):
    def test_admin_and_csrf_gate_then_explicit_execute(self):
        import ast
        import sys
        import time
        import types
        from unittest.mock import patch
        from flask import Flask, jsonify, make_response, redirect, request, session, url_for
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"services/order_share_admin_runtime_patch.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.FunctionDef)
                  and n.name=="_cloud_share_b2_primary_migration")
        node.decorator_list=[]
        allowed=Mock(return_value=False)
        service=types.ModuleType("services.order_b2_primary_migration")
        service.preview=Mock(return_value=m.plan_from_rows("client",state()))
        service.execute_one=Mock(return_value={"complete":True,"source_deleted":False})
        service.MigrationError=m.MigrationError
        ns={"_cloud_admin_allowed":allowed,"jsonify":jsonify,"make_response":make_response,
            "redirect":redirect,"request":request,"session":session,"url_for":url_for,"time":time}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"admin-route","exec"),ns)
        app=Flask(__name__)
        app.secret_key="test-only-session-secret"
        app.add_url_rule("/login", "login", lambda:"login")
        app.add_url_rule("/migrate", view_func=ns[node.name],methods=["GET","POST"])
        client=app.test_client()
        with patch.dict(sys.modules,{"services.order_b2_primary_migration":service}):
            self.assertEqual(client.get("/migrate?customer=client").status_code,302)
            self.assertEqual(client.post("/migrate",data={"customer":"client"}).status_code,403)
            service.preview.assert_not_called()
            service.execute_one.assert_not_called()
            allowed.return_value=True
            self.assertEqual(client.get("/migrate?customer=client").status_code,200)
            self.assertEqual(client.post("/migrate",data={"customer":"client","csrf":"wrong","confirm":"COPY_AND_SWITCH"}).status_code,403)
            service.execute_one.assert_not_called()
            self.assertEqual(client.get("/migrate?customer=client").status_code,200)
            with client.session_transaction() as s:
                csrf=s["order_primary_migration_preview"]["csrf"]
            self.assertEqual(client.post("/migrate",data={"customer":"client","csrf":csrf,"confirm":"COPY_AND_SWITCH"}).status_code,200)
            service.execute_one.assert_called_once_with("client",service.preview.return_value["plan_id"])
