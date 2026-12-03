"""Test the real manifest batch reader with SQLite; no live TiDB/B2."""
import ast
import json
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "services"


class SnapshotBatchTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE cloud_customer_share_snapshot(customer_key PRIMARY KEY, payload, updated_at);
          CREATE TABLE cloud_orders(customer_key,active,order_status);
          INSERT INTO cloud_orders VALUES('missing',1,'ACTIVE'),('cancelled',1,'CANCELLED');
        """)
        self.put("A", {"space":{"orders":[{"order_number":"O","workflows":[{"workflow_number":"W"}]}]}})
        self.put("B", {"space":{"orders":[{"order_number":"P","workflows":[]}]}})
        self.put("bad", {"space":{}})
        self.put("bad_id", {"space":{"orders":[{"workflows":[]}]}})
        self.put("empty_snapshot", {"space":{"orders":[]}})
        self.trace = []
        self.db.set_trace_callback(self.trace.append)
        owner = self
        self.closed = 0
        class Conn:
            active_target = "TIDB1"
            def cursor(self): return owner.db.cursor()
            def close(self): owner.closed += 1
        env = dict(json=json, get_db_connection=Conn, get_cursor=lambda c:c.cursor(),
                   get_row_dict=lambda row,cur:dict(row))
        tree = ast.parse((ROOT / "order_cloud_customer_reconcile.py").read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n,ast.FunctionDef)
                 and n.name in ("_snapshot_manifest","_snapshot_batch")]
        self.assertEqual(len(nodes),2)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"manifest","exec"),env)
        self.read = env["_snapshot_batch"]

    def put(self,key,payload):
        self.db.execute("INSERT INTO cloud_customer_share_snapshot VALUES (?,?,?)",(key,json.dumps(payload),"2026-12-02"))

    def test_one_statement_multiple_customers(self):
        result=self.read(["B","A"])
        self.assertEqual(result["snapshot_batch_version"],1)
        self.assertEqual(result["tidb_workflow_target"],"TIDB1")
        self.assertEqual([r["customer_key"] for r in result["snapshot_batch"]],["B","A"])
        self.assertEqual(result["snapshot_batch"][0]["snapshot_card_keys"],["P"])
        self.assertEqual(result["snapshot_batch"][1]["snapshot_order_numbers"],["O"])
        self.assertEqual(result["snapshot_batch"][1]["snapshot_card_keys"],["W"])
        self.assertEqual(len(self.trace),1)
        self.assertEqual(self.closed,1)

    def test_missing_snapshot_with_source_not_empty(self):
        row=self.read(["missing"])["snapshot_batch"][0]
        self.assertIsNone(row["snapshot_order_numbers"])
        self.assertIsNone(row["snapshot_card_keys"])

    def test_confirmed_empty_and_cancelled_only(self):
        for row in self.read(["absent","cancelled","empty_snapshot"])["snapshot_batch"]:
            self.assertEqual(row["snapshot_order_numbers"],[])
            self.assertEqual(row["snapshot_card_keys"],[])

    def test_bad_snapshot_is_unknown(self):
        for row in self.read(["bad","bad_id"])["snapshot_batch"]:
            self.assertIsNone(row["snapshot_order_numbers"])

    def test_validation_precedes_io(self):
        for bad in [[],["A","A"],[" "],[" A"],[None],["X"*192],["K"+str(i) for i in range(26)]]:
            with self.assertRaises(ValueError): self.read(bad)
        self.assertEqual(self.trace,[])
        self.assertEqual(self.closed,0)

    def test_bound_25(self):
        rows=self.read(["K"+str(i) for i in range(25)])["snapshot_batch"]
        self.assertEqual(len(rows),25)
        self.assertEqual(len(self.trace),1)

    def test_failed_query_propagates(self):
        self.db.execute("DROP TABLE cloud_orders")
        with self.assertRaises(sqlite3.OperationalError): self.read(["A"])
        self.assertEqual(self.closed,1)


if __name__=="__main__": unittest.main()
