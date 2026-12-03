"""Core explicit TiDB slot routing, no live SQL/credentials."""
import ast
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import tidb_targets as t


def load(path,name,env):
    node=next(n for n in ast.parse((ROOT/path).read_text(encoding="utf8")).body
              if isinstance(n,ast.FunctionDef) and n.name==name)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),"exec"),env)
    return env[name]


class ExplicitTargetTests(unittest.TestCase):
    def setUp(self):
        env={"DB_TARGET":"TIDB3","TIDB3_URL":"mysql://new:secret@new.example:4000/newdb",
             "TIDB1_URL":"mysql://old:secret@old.example/olddb",
             "TIDB2_URL":"mysql://old2:secret@old2.example/olddb"}
        self.ctx=patch.dict(os.environ,env,clear=True);self.ctx.start();self.addCleanup(self.ctx.stop)
    def test_new_slot_no_legacy_credentials(self):
        self.assertEqual(t.target_candidates("TIDB2",allow_failover=True),["TIDB3"])
        self.assertEqual(t.preferred_target(),"TIDB3")
        self.assertFalse(t.failover_enabled());self.assertFalse(t.mirror_enabled())
        self.assertEqual(t.target_settings("TIDB3")["host"],"new.example")
        self.assertEqual(t.target_settings("TIDB3")["database"],"newdb")
        del os.environ["TIDB3_URL"]
        self.assertFalse(t.target_configured("TIDB3"))
    def test_reject_extra_mirror_failover(self):
        for flag in ("TIDB_FAILOVER_ENABLED","TIDB_MIRROR_ENABLED"):
            with patch.dict(os.environ,{flag:"1"}):
                with self.assertRaises(ValueError): t.selected_target()
    def test_explicit_exact_connection_carries_target(self):
        calls=[]
        fn=load("database.py","get_db_connection_for_target",dict(
            tidb_valid_target=t.valid_target,AdaptedConnection=lambda raw:raw,
            _raw_mysql_connection_for_target=lambda target,pooled:calls.append((target,pooled)) or SimpleNamespace()))
        c=fn("TIDB3",pooled=False)
        self.assertEqual(c.active_target,"TIDB3")
        self.assertEqual(calls,[("TIDB3",False)])
    def test_no_other_target_lookup_when_pinned(self):
        c=SimpleNamespace()
        env=dict(config=SimpleNamespace(DATABASE_TYPE="tidb"),_select_mysql_connection=lambda:(c,"TIDB3"),
                 tidb_mirror_enabled=lambda:False,tidb_other_target=lambda target:self.fail("inactive target visited"))
        fn=load("database.py","get_db_connection",env)
        self.assertIs(fn(),c)
        self.assertEqual(c.active_target,"TIDB3")
    def test_legacy_auto(self):
        os.environ["DB_TARGET"]="AUTO"
        self.assertEqual(t.target_candidates(),["TIDB1","TIDB2"])
        self.assertEqual(t.target_settings("TIDB2")["host"],"old2.example")
    def test_selected_direct_upload_guard(self):
        calls=[]
        fn=load("services/order_cloud_direct_multi_b2.py","_sync_connection",dict(
            get_db_connection_for_target=lambda target:calls.append(target) or target,
            get_db_connection=lambda:"selected"))
        self.assertEqual(fn({"target":"TIDB3"}),"TIDB3")
        with self.assertRaises(ValueError): fn({"target":"TIDB1"})
        self.assertEqual(calls,["TIDB3"])


if __name__=="__main__": unittest.main()
