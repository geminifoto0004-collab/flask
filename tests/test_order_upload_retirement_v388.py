"""V388 offline contracts. No production database, bucket, or credentials."""
import ast, hashlib, pathlib, re, unittest
from unittest.mock import Mock
ROOT=pathlib.Path(__file__).resolve().parents[1]

def load(file,names,env):
    tree=ast.parse((ROOT/file).read_text("utf-8"))
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert len(nodes)==len(names)
    for n in nodes:n.decorator_list=[]
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes,type_ignores=[])),file,"exec"),env)
    return env

class Lease(unittest.TestCase):
    def setUp(self):
        self.cur=Mock();self.conn=Mock()
        self.busy=type("UploadLeaseBusy",(RuntimeError,),{})
        self.scope=load("services/order_b2_upload_lease_v388.py",{"acquire_on_connection","physical_identity","sign_put"},{
            "get_cursor":lambda c:self.cur,"get_row_dict":lambda row,c:row,
            "GRACE_SECONDS":120,"UploadLeaseBusy":self.busy,"hashlib":hashlib})
    def test_live_other_owner_never_signs(self):
        self.cur.fetchone.return_value={"lease_owner":"other","lease_until":1900,"now_epoch":1000}
        reserve=lambda cfg,key,seconds:self.scope["acquire_on_connection"](self.conn,"key",seconds,"me")
        self.scope["reserve"]=reserve
        s3=Mock()
        with self.assertRaises(self.busy):
            self.scope["sign_put"](s3,{"bucket_name":"test"},"object","image/jpeg",600)
        s3.generate_presigned_url.assert_not_called()
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        self.assertIn("ON DUPLICATE KEY UPDATE",self.cur.execute.call_args_list[0].args[0])
    def test_commit_before_sign(self):
        self.cur.fetchone.return_value={"lease_owner":"me","lease_until":1720,"now_epoch":1000}
        self.scope["reserve"]=lambda cfg,key,seconds:self.scope["acquire_on_connection"](self.conn,"key",seconds,"me")
        s3=Mock()
        def generate(*a,**kw):
            self.conn.commit.assert_called_once()
            self.assertEqual(kw["ExpiresIn"],600)
            return "mock"
        s3.generate_presigned_url.side_effect=generate
        self.assertEqual(self.scope["sign_put"](s3,{"bucket_name":"test"},"object","image/jpeg",600),"mock")
        self.assertEqual(self.cur.execute.call_args_list[0].args[1],("key","me",720))
    def test_key_rotation_does_not_change_identity(self):
        f=self.scope["physical_identity"]
        a={"endpoint":"https://B2.test/","bucket_name":"photos","key_id":"old"}
        b=dict(a,key_id="new",endpoint="https://b2.test")
        self.assertEqual(f(a,"x"),f(b,"x"))
        self.assertNotEqual(f(a,"x"),f(a,"y"))
        self.assertNotEqual(f(a,"x"),f(dict(a,bucket_name="other"),"x"))
    def test_short_lease_fails_closed(self):
        self.cur.fetchone.return_value={"lease_owner":"me","lease_until":1010,"now_epoch":1000}
        with self.assertRaisesRegex(RuntimeError,"UNCONFIRMED"):
            self.scope["acquire_on_connection"](self.conn,"key",600,"me")
        self.conn.commit.assert_not_called()

class Retirement(unittest.TestCase):
    def setUp(self):
        self.scope=load("services/order_b2_retirement_preflight_v388.py",{"classify_outcome","allowed_path"},{"re":re})
    def test_dual_hidden_not_authorization(self):
        f=self.scope["classify_outcome"]
        a={"TIDB1":{"state":"all_hidden"},"TIDB2":{"state":"all_hidden"}}
        self.assertEqual(f(a,"clear_in_current_coordinator"),"DUAL_HIDDEN_NEEDS_FENCE_AND_LOCAL_PROOF")
        self.assertEqual(f(a,"active"),"UPLOAD_IN_FLIGHT")
        self.assertEqual(f(a,"unconfirmed"),"UNCONFIRMED")
    def test_unknown_other_target_never_eligible(self):
        f=self.scope["classify_outcome"]
        a={"TIDB1":{"state":"all_hidden"},"TIDB2":{"state":"unconfirmed"}}
        self.assertEqual(f(a,"clear_in_current_coordinator"),"UNCONFIRMED")
        a["TIDB2"]["state"]="protected"
        self.assertEqual(f(a,"clear_in_current_coordinator"),"PROTECTED")
    def test_safe_path(self):
        f=self.scope["allowed_path"]
        for prefix in ["order-cloud/images/ab/","order-cloud/thumbs/ab/","customers/c_abc/orders/x/images/"]:
            self.assertTrue(f(prefix+"a"*64+".jpg"))
        for prefix in ["order-cloud/registry/","order-cloud/images/../","other/"]:
            self.assertFalse(f(prefix+"a"*64+".jpg"))
    def test_legacy_destructive_handlers_refuse(self):
        funcs=load("services/order_cloud_asset_admin.py",{"order_cloud_admin_asset_delete","order_cloud_admin_delete_orphans"},
            {"_order_cloud_auth_source":lambda:("ORDER",None),"jsonify":lambda x:x})
        for name in ["order_cloud_admin_asset_delete","order_cloud_admin_delete_orphans"]:
            body,code=funcs[name]()
            self.assertEqual(code,409)
            self.assertFalse(body["deletion_authorized"])
    def test_existing_cleanup_stays_closed(self):
        f=load("services/order_b2_safe_cleanup_v279.py",{"_execute"},{})["_execute"]
        with self.assertRaises(PermissionError):f({"word":"DELETE"})
if __name__=="__main__":unittest.main()
