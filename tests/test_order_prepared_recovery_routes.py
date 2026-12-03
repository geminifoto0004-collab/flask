"""Isolated route and real logistics function contract tests."""
import ast
import json
from pathlib import Path
import sqlite3
import unittest

ROOT=Path(__file__).resolve().parents[1]

class PreparedRecoveryRoutes(unittest.TestCase):
    def test_index_has_one_authorized_route(self):
        routes=[]
        for path in ("blueprints/b2_test_bp.py","services/order_cloud_index_v281.py"):
            src=(ROOT/path).read_text(encoding="utf-8")
            for fn in ast.parse(src).body:
                if isinstance(fn,ast.FunctionDef) and any(
                    isinstance(dec,ast.Call) and dec.args and isinstance(dec.args[0],ast.Constant)
                    and dec.args[0].value=="/api/order-cloud/sync/orders-index"
                    for dec in fn.decorator_list):
                    routes.append((path,ast.get_source_segment(src,fn)))
        self.assertEqual(len(routes),1)
        self.assertEqual(routes[0][0],"services/order_cloud_index_v281.py")
        self.assertIn('authorized("replicas:verify-repair")',routes[0][1])
        self.assertIn("valid_target(requested_target)",routes[0][1])

    def test_logistics_target_checked_before_write(self):
        path=ROOT/"services/order_cloud_service.py"
        fn=next(n for n in ast.parse(path.read_text(encoding="utf-8")).body
                if isinstance(n,ast.FunctionDef) and n.name=="sync_logistics_batch")
        fn.decorator_list=[]
        db=sqlite3.connect(":memory:"); self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        db.execute("CREATE TABLE cloud_orders (order_number TEXT, customer_key TEXT, active INT, render_payload TEXT, updated_at TEXT)")
        db.execute("INSERT INTO cloud_orders VALUES ('O1','C1',1,'{}',NULL)")
        db.commit()
        class Conn:
            active_target="TIDB1"
            def cursor(self):return db.cursor()
            def rollback(self):db.rollback()
            def commit(self):db.commit()
            def close(self):pass
        conn=Conn()
        env={"json":json,"get_db_connection":lambda:conn,"get_cursor":lambda c:c.cursor(),
             "get_row_dict":lambda row,cur:dict(row)}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),str(path),"exec"),env)
        sync=env["sync_logistics_batch"]
        items=[{"order_number":"O1","logistics":[{"pickup_status":"picked_up"}]}]
        with self.assertRaisesRegex(ValueError,"target changed"):sync(items,expected_target="TIDB3")
        self.assertEqual(db.execute("SELECT render_payload FROM cloud_orders").fetchone()[0],"{}")
        conn.active_target="TIDB3"
        result=sync(items,expected_target="TIDB3")
        self.assertEqual(result["target"],"TIDB3")
        self.assertEqual(result["orders"],["O1"])
        self.assertEqual(json.loads(db.execute("SELECT render_payload FROM cloud_orders").fetchone()[0])["logistics"],items[0]["logistics"])

if __name__=="__main__":unittest.main()
