import ast
import json
import pathlib
import re
import unittest
from unittest.mock import Mock
ROOT=pathlib.Path(__file__).resolve().parents[1]
def load(path,name,env):
    tree=ast.parse((ROOT/path).read_text("utf8"))
    node=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name==name)
    exec(compile(ast.Module(body=[node],type_ignores=[]),path,"exec"),env)
    return env[name]

class V389Tests(unittest.TestCase):
    def test_proxy_media_reserves_same_lease(self):
        reserve=Mock(return_value=123)
        fn=load("services/order_b2_upload_lease_v388.py","reserve_media_write",{"reserve":reserve})
        cfg={}
        self.assertEqual(fn(cfg,"order-cloud/thumbs/aa/x.jpg"),123)
        reserve.assert_called_once_with(cfg,"order-cloud/thumbs/aa/x.jpg",600)
        self.assertIsNone(fn(cfg,"order-cloud/registry/v385/x.json.gz"))
        self.assertEqual(reserve.call_count,1)
    def test_preserve_pruned_metadata(self):
        for p in ["services/order_public_share_fast.py","services/order_cloud_customer_storage_admin.py"]:
            source=(ROOT/p).read_text("utf8")
            self.assertIn("UPDATE cloud_assets SET active=FALSE",source)
            self.assertNotIn("DELETE FROM cloud_assets WHERE customer_key=?",source)
    def test_observation_is_not_deletion_authority(self):
        env={"HEX":re.compile(r"^[0-9a-f]{64}$"),"STATES":{"PROTECTED"},
             "TARGETS":("TIDB1","TIDB2"),"json":json}
        f=load("services/order_b2_retirement_registry_v389.py","_validated_payload",env)
        row={"object_key":"x","storage_backend":"b2_primary","targets":{"TIDB1":{},"TIDB2":{}},
             "state":"PROTECTED","lease_state":"active","deletion_authorized":False}
        self.assertFalse(json.loads(f("a"*64,row)[2])["deletion_authorized"])
        row["deletion_authorized"]=True
        with self.assertRaises(ValueError):f("a"*64,row)
    def test_partial_replica_failure_visible(self):
        a,b=Mock(),Mock()
        cursor=Mock()
        b.commit.side_effect=RuntimeError("unavailable")
        env={"_validated_payload":lambda i,e:("b2_primary","x","{}"),"TARGETS":("TIDB1","TIDB2"),
             "target_configured":lambda t:True,"get_db_connection_for_target":lambda t:a if t=="TIDB1" else b,
             "get_cursor":lambda conn:cursor}
        f=load("services/order_b2_retirement_registry_v389.py","save_observation",env)
        self.assertEqual(f("a"*64,{"state":"PROTECTED"}),{"TIDB1":"saved","TIDB2":"unconfirmed"})
        a.commit.assert_called_once();b.rollback.assert_called_once()
        a.close.assert_called_once();b.close.assert_called_once()
    def test_physical_delete_stays_blocked(self):
        f=load("services/order_b2_safe_cleanup_v279.py","_execute",{})
        with self.assertRaises(PermissionError):f({"word":"DELETE"})
if __name__=="__main__":unittest.main()
