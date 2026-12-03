"""G acceptance: real route guard and media verifier, with deliberately denied old services."""
import importlib.util
import io
import os
from pathlib import Path
import sqlite3
import sys
import types
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import tidb_targets as t
import b2_targets as b
spec=importlib.util.spec_from_file_location("isolation",ROOT/"services/order_recovery_isolation.py")
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{"DB_TARGET":"TIDB3","TIDB3_URL":"mysql://fixture:secret@new.invalid:4000/newdb",
            "ORDER_RECOVERY_ISOLATED":"1","TIDB_FAILOVER_ENABLED":"0","TIDB_MIRROR_ENABLED":"0",
            "ORDER_B2_ACTIVE_ONLY":"1","ORDER_B2_PREFERRED_BACKEND":"b2_3","B2_3_KEY_ID":"new",
            "B2_3_APPLICATION_KEY":"test","B2_3_BUCKET_NAME":"newbucket","B2_3_ENDPOINT":"https://new.invalid"},clear=True)
        self.env.start();self.addCleanup(self.env.stop)
        self.db=sqlite3.connect(":memory:");self.addCleanup(self.db.close);self.db.row_factory=sqlite3.Row
        self.db.execute("CREATE TABLE cloud_assets(asset_key,sha256,object_key,storage_backend,file_size,thumb_object_key,thumb_sha256,thumb_file_size,content_type,active,customer_visible)")
        self.key="a"*64
        self.db.execute("INSERT INTO cloud_assets VALUES (?,?,?,?,?,?,?,?,?,?,?)",(self.key,"b"*64,"original","b2_3",3,"thumb","c"*64,2,"image/jpeg",1,1))
        self.db.commit()
        owner=self
        self.calls=[];self.object_bytes={"original":b"abc","thumb":b"ab"};self.target="TIDB3"
        class Conn:
            @property
            def active_target(self):return owner.target
            def cursor(self):return owner.db.cursor()
            def close(self):pass
        class Bucket:
            def get_object(self,**kw):
                owner.calls.append(("get",kw["Bucket"],kw["Key"]))
                if kw["Bucket"]!="newbucket":raise AssertionError("OLD B2 called")
                if kw["Range"]!="bytes=0-0":raise AssertionError("not a range probe")
                raw=owner.object_bytes[kw["Key"]]
                return {"ResponseMetadata":{"HTTPStatusCode":206},"ContentRange":f"bytes 0-0/{len(raw)}","Body":io.BytesIO(raw[:1])}
        def connect():
            if t.target_candidates()!=["TIDB3"]:raise AssertionError("OLD TiDB called")
            t.pymysql_kwargs("TIDB3")
            self.calls.append(("db","TIDB3"))
            return Conn()
        def client(backend):
            if backend!="b2_3":raise AssertionError("OLD B2 called")
            self.calls.append(("client",backend))
            return Bucket(),b.config(backend,required=True)
        db=types.ModuleType("database");db.get_db_connection=connect;db.get_cursor=lambda c:c.cursor();db.get_row_dict=lambda r,c:dict(r)
        svc=types.ModuleType("services");assets=types.ModuleType("services.order_cloud_asset_service");assets._backend_client=client
        ctx=patch.dict(sys.modules,{"database":db,"services":svc,"services.order_cloud_asset_service":assets})
        ctx.start();self.addCleanup(ctx.stop)

    def test_only_selected_slots_and_physical_original_thumb(self):
        proof=m.isolation_proof("TIDB3","b2_3")
        self.assertTrue(proof["inactive_settings_absent"])
        result=m.verify_media("TIDB3","b2_3",[self.key])
        self.assertEqual(result["isolation"],proof)
        self.assertEqual(result["objects_read"],2)
        self.assertEqual(self.calls,[("db","TIDB3"),("client","b2_3"),("get","newbucket","original"),("get","newbucket","thumb")])

    def test_old_credentials_are_rejected_before_io(self):
        for name in ("TIDB1_URL","TIDB2_HOST","DATABASE_URL","MYSQL_HOST","B2_KEY_ID","B2_2_ENDPOINT","B2_4_BUCKET_NAME","ORDER_CDN_BASE_URL"):
            with patch.dict(os.environ,{name:"not-for-this-service"}):
                with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",[self.key])
        self.assertEqual(self.calls,[])

    def test_direct_old_connection_guard_even_with_credentials(self):
        with patch.dict(os.environ,{"TIDB1_URL":"mysql://old:secret@old.invalid/old"}):
            with self.assertRaisesRegex(ValueError,"forbids inactive"):t.pymysql_kwargs("TIDB1")
        with self.assertRaises(ValueError):b.config("b2_primary",required=True)

    def test_route_fingerprint_changes_when_physical_bucket_changes(self):
        old=m.isolation_proof("TIDB3","b2_3")
        with patch.dict(os.environ,{"B2_3_BUCKET_NAME":"other"}):
            self.assertNotEqual(m.isolation_proof("TIDB3","b2_3"),old)

    def test_stale_backend_row_stops_before_bucket(self):
        self.db.execute("UPDATE cloud_assets SET storage_backend='b2_primary'")
        with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",[self.key])
        self.assertEqual(self.calls,[("db","TIDB3")])

    def test_wrong_target_and_missing_asset_never_read_bucket(self):
        self.target="TIDB1"
        with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",[self.key])
        self.target="TIDB3"
        with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",["d"*64])
        self.assertEqual(self.calls,[("db","TIDB3"),("db","TIDB3")])

    def test_missing_thumbnail_and_wrong_size_fail(self):
        del self.object_bytes["thumb"]
        with self.assertRaises(KeyError):m.verify_media("TIDB3","b2_3",[self.key])
        self.object_bytes["thumb"]=b"too large"
        with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",[self.key])

    def test_bad_list_no_io(self):
        for keys in ([],[self.key,self.key],["bad"],["a"*64]*5):
            with self.assertRaises(ValueError):m.verify_media("TIDB3","b2_3",keys)
        self.assertEqual(self.calls,[])

if __name__=="__main__":unittest.main()
