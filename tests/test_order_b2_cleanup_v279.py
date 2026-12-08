"""V279 B2 destructive endpoint guardrails; no live TiDB or B2 calls."""
import ast
import pathlib
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[1]
SOURCE=(ROOT/"services/order_b2_safe_cleanup_v279.py").read_text("utf-8")
TREE=ast.parse(SOURCE)


def pure(name, ns):
    import copy
    fn=next(node for node in TREE.body if isinstance(node,ast.FunctionDef) and node.name==name)
    wrapper=ast.Module(body=[copy.deepcopy(fn)],type_ignores=[])
    exec(compile(ast.fix_missing_locations(wrapper),"<v279>", "exec"),ns)
    return ns[name]


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.fn=pure("_eligible_reason",{
            "CANCELLED":{"CANCELADO","CANCELLED"},
            "pending_pickup":lambda order:any(
                str(x.get("status") or "").upper()=="ARRIVED_IQUIQUE" and
                x.get("pickup_status")!="picked_up"
                for x in order.get("logistics",[])),
            "retention_reason":lambda order,asset,active:(
                "candidate_completed_over_three_months" if
                order.get("old") and asset.get("sha256")=="abc"
                else "keep_recent_completion"),
        })
        self.asset={"sha256":"abc","workflow_key":"X"}
        self.ready={"order_status":"ACTIVE","old":True,
                    "workflows":[{"status":"COMPLETED"}],
                    "logistics":[{"status":"ARRIVED_IQUIQUE","pickup_status":"picked_up"}]}

    def test_cancelled_even_if_recent(self):
        order={**self.ready,"order_status":"CANCELADO","old":False}
        self.assertEqual(self.fn(order,self.asset,[{"history_scope":"current"}],True),"cancelled_order")

    def test_pending_pickup_protects_even_cancelled(self):
        order={**self.ready,"order_status":"CANCELADO",
               "logistics":[{"status":"ARRIVED_IQUIQUE","pickup_status":"pending"}]}
        self.assertEqual(self.fn(order,self.asset,[],True),"")

    def test_old_completed_picked_up(self):
        self.assertEqual(self.fn(self.ready,self.asset,[{"history_scope":"current"}],True),"completed_picked_up")

    def test_long_history_share_protects(self):
        self.assertEqual(self.fn(self.ready,self.asset,[{"history_scope":"all"}],True),"")
        self.assertEqual(self.fn(self.ready,self.asset,[{"history_scope":"12m"}],True),"")

    def test_unknown_pickup_never_deletes(self):
        order={**self.ready,"logistics":[]}
        self.assertEqual(self.fn(order,self.asset,[{"history_scope":"current"}],True),"")

    def test_partial_shipment_never_deletes(self):
        order={**self.ready,"logistics":[
            {"status":"ARRIVED_IQUIQUE","pickup_status":"picked_up"},
            {"status":"CAMINO","pickup_status":"pending"}]}
        self.assertEqual(self.fn(order,self.asset,[{"history_scope":"current"}],True),"")

    def test_incomplete_workflow_never_deletes(self):
        order={**self.ready,"workflows":[{"status":"EN_PROCESO"}]}
        self.assertEqual(self.fn(order,self.asset,[{"history_scope":"current"}],True),"")

    def test_missing_share_requires_local_proof_at_execute(self):
        self.assertEqual(self.fn(self.ready,self.asset,[],True),"no_active_share")
        execute=pure('_execute',{})
        with self.assertRaisesRegex(PermissionError,'cross_target_retirement_fence_unverified'):
            execute({'evidence':{'1':'proof'}})

    def test_default_execute_disabled_and_uppercase_delete(self):
        execute=pure('_execute',{})
        for body in ({},{'word':'DELETE','plan_token':'test','evidence':{'1':'proof'}}):
            with self.assertRaises(PermissionError):
                execute(body)
        self.assertIn('"execution_enabled":False',SOURCE)

    def test_independent_tidb_references_protected(self):
        self.assertIn("def _other_target_clear",SOURCE)
        self.assertIn("target_configured",SOURCE)
        self.assertIn("active=TRUE AND storage_backend=%s",SOURCE)
        self.assertIn("not _other_target_clear(row, target)",SOURCE)

    def test_no_legacy_destructive_routes(self):
        self.assertNotIn("admin-delete",SOURCE)
        self.assertNotIn("DELETE FROM cloud_assets",SOURCE)
        execute=pure("_execute",{})
        with self.assertRaises(PermissionError):
            execute({"word":"DELETE"})
        self.assertIn("list_object_versions",SOURCE)


if __name__=="__main__":
    unittest.main()
