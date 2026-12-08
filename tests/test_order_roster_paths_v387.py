"""V387 roster and non-destructive prune regression tests (no real DB/B2)."""
import ast
import pathlib
import unittest
from unittest.mock import Mock
ROOT=pathlib.Path(__file__).resolve().parents[1]

def load(path,name,env):
    source=(ROOT/path).read_text("utf-8")
    tree=ast.parse(source)
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    node.decorator_list=[]
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),path,"exec"),env)
    return env[name]

class Roster(unittest.TestCase):
    def test_two_distinct_tokens_and_count(self):
        cur=Mock()
        rows=[dict(token_hash="a"*64,customer_key="NELSON",customer_name="NELSON CHINO",
                   status="active",directory_active=1,expires_at=None),
              dict(token_hash="b"*64,customer_key="NELSON",customer_name="NELSON CHINO",
                   status="active",directory_active=1,expires_at=None),
              dict(token_hash="c"*64,customer_key="NELSON",customer_name="NELSON CHINO",
                   status="active",directory_active=0,expires_at=None)]
        cur.fetchall.side_effect=[rows,[]]
        conn=Mock();conn.active_target="TIDB1"
        fn=load("services/order_share_admin_runtime_patch.py","_share_admin_state",{
            "_order_cloud_auth_source":lambda:("ORDER",None),"_ensure_columns":lambda:None,
            "get_db_connection":lambda:conn,"get_cursor":lambda _:cur,"get_row_dict":lambda row,cur:row,
            "_dt_epoch":lambda _:0,"_dt_iso":lambda _:None,"time":__import__("time"),
            "request":Mock(args={}),"jsonify":lambda x:x})
        result=fn()["result"]
        self.assertTrue(result["roster_complete"]);self.assertEqual(result["directory_active_count"],2)
        self.assertEqual(result["target"],"TIDB1")
        self.assertEqual([r["share_id"] for r in result["shares"] if r["directory_active"]],["a"*64,"b"*64])
        sql=cur.execute.call_args_list[0].args[0]
        self.assertIn("c.active=TRUE",sql);self.assertIn("s.expires_at>UTC_TIMESTAMP()",sql)
        conn.close.assert_called_once()
    def test_empty_roster_is_complete(self):
        cur=Mock();cur.fetchall.return_value=[]
        conn=Mock();conn.active_target="TIDB2"
        fn=load("services/order_share_admin_runtime_patch.py","_share_admin_state",{
            "_order_cloud_auth_source":lambda:("ORDER",None),"_ensure_columns":lambda:None,
            "get_db_connection":lambda:conn,"get_cursor":lambda _:cur,"get_row_dict":lambda row,cur:row,
            "_dt_epoch":lambda _:0,"_dt_iso":lambda _:None,"time":__import__("time"),
            "request":Mock(args={}),"jsonify":lambda x:x})
        result=fn()["result"];self.assertEqual(result["shares"],[]);self.assertEqual(result["directory_active_count"],0)
        self.assertTrue(result["roster_complete"])
    def test_prune_preserves_path_rows(self):
        cur=Mock();cur.fetchone.return_value=("100",);cur.rowcount=2;conn=Mock()
        for allowed in ([],["a"*64]):
            cur.reset_mock();conn.reset_mock()
            fn=load("services/order_cloud_direct_b2.py","order_cloud_asset_prune",{
                "_order_cloud_auth_source":lambda:("ORDER",None),"_ensure_order_cloud_tables":lambda:None,
                "_validate_sha256":lambda v:v,"get_db_connection":lambda:conn,"get_cursor":lambda _:cur,
                "request":Mock(get_json=Mock(return_value={"order_number":"100","allowed_sha256":allowed})),
                "jsonify":lambda x:x})
            result=fn()["result"]
            self.assertEqual(result["deleted_metadata_rows"],0);self.assertEqual(result["disabled_metadata_rows"],2)
            sql=cur.execute.call_args.args[0]
            self.assertIn("UPDATE cloud_assets SET active=FALSE",sql)
            self.assertNotIn("DELETE FROM",sql);conn.commit.assert_called_once()

if __name__=="__main__":unittest.main()
