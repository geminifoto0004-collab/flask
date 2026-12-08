"""Offline V385 shared receipt and path policy regression tests."""
import ast
import gzip
import hashlib
import io
import json
import re
import threading
import time
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock
ROOT=Path(__file__).resolve().parents[1]/"services"

def load(file,names,scope):
    tree=ast.parse((ROOT/file).read_text("utf-8"))
    selected=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert len(selected)==len(names)
    exec(compile(ast.Module(body=selected,type_ignores=[]),file,"exec"),scope)
    return scope

def scope():
    return load("order_cloud_registry_receipts_v385.py",
        {"_json","_digest","_namespace","_key","_storage_id","_not_found",
         "_path_allowed","_identity","merge_paths","_encode","_decode","find_confirmed_path"},
        {"gzip":gzip,"hashlib":hashlib,"io":io,"json":json,"time":time,
         "VERSION":385,"MAX_ROWS":20000,"MAX_RAW":16*1024*1024,
         "MAX_COMPRESSED":4*1024*1024,"_HEX":re.compile(r"^[a-f0-9]{64}$"),
         "_LOCK":threading.RLock(),"_READ_COOLDOWN":{}})

def row(s,backend="b2_primary",key=None):
    sha="a"*64
    return dict(asset_key="b"*64,customer_key="CUSTOMER",sha256=sha,
        storage_backend=backend,file_size=100,object_key=key or
        "customers/c_"+s["_namespace"]("CUSTOMER")[:24]+"/assets/"+sha+".jpg",
        thumb_object_key="",active=True,customer_visible=True)

class SharedReceipt(TestCase):
    def test_keep_old_paths_when_metadata_removed(self):
        s=scope()
        old=row(s)
        other=row(s,key="order-cloud/images/aa/"+old["sha256"]+".jpg")
        self.assertEqual(len(s["merge_paths"]([old],[other])),2)
        self.assertEqual(s["merge_paths"]([old],[]),[old])
    def test_receipt_scope_binding(self):
        s=scope();r=row(s)
        packed=s["_encode"](dict(version=385,customer_key="CUSTOMER",target="TIDB1",
            backend="b2_primary",paths=[r]))
        self.assertEqual(s["_decode"](packed,"CUSTOMER","TIDB1","b2_primary"),[r])
        with self.assertRaises(ValueError):
            s["_decode"](packed,"OTHER","TIDB1","b2_primary")
        with self.assertRaises(ValueError):
            s["_decode"](packed,"CUSTOMER","TIDB2","b2_primary")
    def test_no_foreign_or_unsafe_key(self):
        s=scope()
        self.assertFalse(s["_path_allowed"](row(s,key="customers/c_other/assets/"+"a"*64+".jpg"),"CUSTOMER","b2_primary"))
        self.assertFalse(s["_path_allowed"](row(s,key="order-cloud/images/../"+"a"*64+".jpg"),"CUSTOMER","b2_primary"))
    def test_receipt_not_enough_without_physical_head(self):
        s=scope();r=row(s);client=Mock()
        s.update(backend_ready=lambda b:True,config_for_backend=lambda b,required=True:
            {"endpoint":"test","bucket_name":"test","key_id":"test"},
            client_for_backend=lambda b:client,_read=lambda c,t,b:[r] if t=="TIDB2" else [])
        client.head_object.return_value={"ContentLength":100}
        self.assertEqual(s["find_confirmed_path"]("CUSTOMER","a"*64,100,backends=["b2_primary"]),
            ("b2_primary",r["object_key"],100))
        client.head_object.return_value={"ContentLength":99}
        self.assertIsNone(s["find_confirmed_path"]("CUSTOMER","a"*64,100,backends=["b2_primary"]))
    def test_cooldown_avoids_repeated_unknown_receipt_reads(self):
        s=scope();client=Mock();read=Mock(side_effect=RuntimeError("quota"))
        s.update(backend_ready=lambda b:True,config_for_backend=lambda b,required=True:
            {"endpoint":"test","bucket_name":"test","key_id":"test"},
            client_for_backend=lambda b:client,_read=read)
        for _ in range(2):
            self.assertIsNone(s["find_confirmed_path"]("CUSTOMER","a"*64,100,backends=["b2_primary"]))
        self.assertEqual(read.call_count,1)
        client.head_object.assert_not_called()
    def test_deletion_disabled(self):
        f=load("order_b2_safe_cleanup_v279.py",{"_execute"},{})["_execute"]
        with self.assertRaises(PermissionError):
            f({"word":"DELETE"})
if __name__=="__main__":main()
