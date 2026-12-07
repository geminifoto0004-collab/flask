"""Historical link compatibility without weakening the authoritative share policy."""
import hashlib
import importlib.util
import io
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet

ROOT=Path(__file__).resolve().parents[1]
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,ROOT/path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

ring=load("keyring_test","services/order_share_signing_keyring.py")
links=load("links_test","services/order_share_links.py")
A="a1"*32
B="b2"*32
C="c3"*32
class Store:
    def __init__(self,private=True):
        self.data={}
        self.private=private
    def list_objects_v2(self,**kw):
        return {"Contents":[{"Key":k} for k in self.data if k.startswith(kw["Prefix"])]}
    def get_object(self,**kw):return {"Body":io.BytesIO(self.data[kw["Key"]])}
    def put_object(self,**kw):self.data[kw["Key"]]=kw["Body"]
    def get_bucket_acl(self,**kw):return {"Grants":[{"Grantee":{"Type":"CanonicalUser" if self.private else "Group"}}]}

class KeyringTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr,links,"_KEY",None)
        self.env=patch.dict(os.environ,{"AUTOMATION_MASTER_KEY":"stable-test-secret-not-production","ORDER_SHARE_KEY_MIGRATION":"1","ORDER_RECOVERY_ISOLATED":""},clear=True)
        self.env.start();self.addCleanup(self.env.stop)
        self.cipher=patch.object(ring,"_cipher",return_value=Fernet(Fernet.generate_key()))
        self.cipher.start();self.addCleanup(self.cipher.stop)
        self.mod=patch.dict(sys.modules,{"services.order_share_signing_keyring":ring})
        self.mod.start();self.addCleanup(self.mod.stop)
        links._KEY=None
    def test_old_keys_and_stable_new_signature(self):
        identity=hashlib.sha256(b"share1").hexdigest()
        with patch.object(ring,"legacy_keys",return_value=(bytes.fromhex(A),bytes.fromhex(B))):
            old1="m1_"+identity+"_"+links._signature(identity,bytes.fromhex(A))
            old2="m1_"+identity+"_"+links._signature(identity,bytes.fromhex(B))
            new=links.share_link_token(identity)
            for token in (old1,old2,new):
                self.assertEqual(links.share_token_hash(token),identity)
            self.assertNotEqual(new,old1)
            self.assertNotEqual(new,old2)
            self.assertNotEqual(links.share_token_hash(old1.replace(identity,"f"*64)),"f"*64)
            self.assertNotEqual(links.share_token_hash(old1[:-2]+"aa"),identity)
            self.assertEqual(links.share_token_hash("raw"),hashlib.sha256(b"raw").hexdigest())
        with patch.object(ring,"legacy_keys",side_effect=AssertionError("new links must not use storage")):
            self.assertEqual(links.share_token_hash(new),identity)
            self.assertEqual(links.share_link_token(identity),new)
    def test_immutable_encrypted_key_backup(self):
        store=Store()
        ring._copy_keys(store,"bucket",set(),{A,B})
        self.assertEqual(ring._read_bucket(store,"bucket"),{A,B})
        previous=dict(store.data)
        ring._copy_keys(store,"bucket",{A,B},{A,B,C})
        self.assertEqual(ring._read_bucket(store,"bucket"),{A,B,C})
        for name,value in previous.items():self.assertEqual(store.data[name],value)
        self.assertNotIn(A.encode(),b"".join(store.data.values()))
        with self.assertRaises(ValueError):ring._copy_keys(Store(False),"bucket",set(),{A})
        first=ring._object_name(A)
        store.data[first]=store.data[ring._object_name(B)]
        with self.assertRaises(ValueError):ring._read_bucket(store,"bucket")
    def test_migration_reads_both_tidb_and_copies_to_two_buckets(self):
        one,two=Store(),Store()
        exact=[]
        def connect(target):
            exact.append(target)
            return types.SimpleNamespace(active_target=target)
        db=types.SimpleNamespace(get_db_connection=lambda:types.SimpleNamespace(active_target="TIDB1"),
            get_db_connection_for_target=connect)
        targets=types.SimpleNamespace(target_configured=lambda t:True)
        directory=types.SimpleNamespace(_bot_stores=lambda:[("b2_primary",one,"one",None),("b2_secondary",two,"two",None)],
            read_registry=lambda *a:None,master_key=lambda:b"test")
        mods={"database":db,"tidb_targets":targets,"services.order_share_directory_b2":directory}
        with patch.dict(sys.modules,mods),patch.object(ring,"_read_db",side_effect=lambda conn:A if conn.active_target=="TIDB1" else B):
            keys,complete=ring._collect(set())
            self.assertTrue(complete);self.assertEqual(keys,{A,B});self.assertEqual(exact,["TIDB2"])
            self.assertEqual(ring._read_bucket(one,"one"),{A,B})
            self.assertEqual(ring._read_bucket(two,"two"),{A,B})
            # Restore isolated from only B2-secondary without opening an old DB.
            exact.clear()
            db.get_db_connection=lambda:types.SimpleNamespace(active_target="TIDB3")
            directory._bot_stores=lambda:[("b2_3",two,"two",None)]
            with patch.dict(os.environ,{"ORDER_RECOVERY_ISOLATED":"1"}):
                keys,complete=ring._collect(set())
            self.assertEqual(keys,{A,B});self.assertTrue(complete);self.assertEqual(exact,[])
if __name__=="__main__":unittest.main()
