"""Exercise real portable encryption and restore logic, using isolated SQLite."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("portable",ROOT/"services/order_share_recovery_bundle.py")
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
KEY=bytes(range(32))
NS="xingwang-test"
NOW=1764691200


def make_conn(target):
    db=sqlite3.connect(":memory:")
    db.row_factory=sqlite3.Row
    for table, cols in m.TABLES.items():
        db.execute("CREATE TABLE "+table+" ("+",".join(cols)+")")
    db.commit()
    class Cursor:
        def __init__(self): self.cur=db.cursor()
        def execute(self,sql,args=()):
            if sql=="SET TRANSACTION ISOLATION LEVEL REPEATABLE READ": return
            if sql=="START TRANSACTION": sql="BEGIN"
            return self.cur.execute(sql,args)
        def __getattr__(self,n): return getattr(self.cur,n)
    class Conn:
        active_target=target
        def cursor(self): return Cursor()
        def rollback(self): return db.rollback()
        def commit(self): return db.commit()
        def close(self): db.close()
    return Conn(),db


def state():
    rows=[]
    for token,status in [("a"*64,"active"),("b"*64,"revoked"),("c"*64,"expired")]:
        rows.append(dict(token_hash=token,customer_key="CUSTOMER",mode="LIVE",status=status,
            source_site="ORDER",history_scope="current",status_filter_mode="simple",
            include_cancelled=0,created_at="2026-12-02 12:00:00",expires_at=None,
            show_pdf_pages=1,allow_report_pdf_download=0,show_images=0,
            show_workflow_images=1,access_count=3,last_accessed_at=None))
    return dict(format=m.FORMAT,namespace=NS,source_target="TIDB1",captured_at=NOW,
        tables={"cloud_share_tokens":rows,"cloud_share_order_visibility":[
            dict(token_hash="a"*64,order_number="O1",show_order=1,show_images=None,
                 show_workflow_images=0,show_logistics=0,updated_at="2026-12-02 12:00:00")],
            "cloud_share_link_keys":[dict(key_id=1,signing_key="d"*64)]})


def put(db,s):
    for table,columns in m.TABLES.items():
        db.executemany("INSERT INTO "+table+" ("+",".join(columns)+") VALUES ("+
                       ",".join("?" for _ in columns)+")",
                       [tuple(row[k] for k in columns) for row in s["tables"][table]])
    db.commit()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.state=state()
        self.bundle=m.seal(self.state,KEY,NS)
        self.conn,self.db=make_conn("TIDB3")
        self.addCleanup(self.conn.close)
    def restore(self,**kw):
        options=dict(expected_target="TIDB3",confirmed_sha256=self.bundle["sha256"],
                     offline_confirmed=True,now=NOW+10)
        options.update(kw)
        return m.restore_empty(self.conn,lambda c:c.cursor(),lambda r,c:dict(r),
                               self.bundle,KEY,NS,**options)
    def test_roundtrip_keeps_revocations_and_key(self):
        self.assertEqual(m.unseal(self.bundle,KEY,NS),self.state)
        self.assertNotIn("CUSTOMER",json.dumps(self.bundle))
        self.assertNotIn("d"*64,json.dumps(self.bundle))
        self.assertNotEqual(m.seal(self.state,KEY,NS),self.bundle)
    def test_wrong_key_namespace_tamper(self):
        for b,key,ns in [(self.bundle,bytes(32),NS),(self.bundle,KEY,"wrong"),
                          (dict(self.bundle,sha256="0"*64),KEY,NS)]:
            with self.assertRaises(Exception): m.unseal(b,key,ns)
    def test_actual_restore_all_exact_rows(self):
        r=self.restore()
        self.assertEqual(r,{"target":"TIDB3","restored_share_rows":3})
        for table,expected in self.state["tables"].items():
            self.assertEqual([dict(x) for x in self.db.execute("SELECT * FROM "+table)],expected)
    def test_refuses_live_or_stale_or_wrong_target(self):
        for kw in [dict(offline_confirmed=False),dict(confirmed_sha256="bad"),
                   dict(expected_target="TIDB2"),dict(now=NOW+601),dict(now=NOW-1)]:
            with self.assertRaises(ValueError): self.restore(**kw)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM cloud_share_tokens").fetchone()[0],0)
    def test_nonempty_never_overwritten(self):
        self.db.execute("INSERT INTO cloud_share_link_keys VALUES (1,?)",("e"*64,))
        self.db.commit()
        with self.assertRaises(ValueError): self.restore()
        self.assertEqual(self.db.execute("SELECT signing_key FROM cloud_share_link_keys").fetchone()[0],"e"*64)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM cloud_share_tokens").fetchone()[0],0)
    def test_atomic_failure(self):
        self.db.execute("CREATE TRIGGER fail BEFORE INSERT ON cloud_share_link_keys BEGIN SELECT RAISE(ABORT,'simulated'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError): self.restore()
        for table in m.TABLES:
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0],0)
    def test_unknown_schema_refused(self):
        self.db.execute("ALTER TABLE cloud_share_tokens ADD COLUMN future_permission")
        with self.assertRaises(ValueError): self.restore()
    def test_read_only_source(self):
        conn,db=make_conn("TIDB1"); self.addCleanup(conn.close)
        put(db,self.state)
        changes=db.total_changes
        captured=m.read_state(conn,lambda c:c.cursor(),lambda r,c:dict(r),NS,now=NOW)
        self.assertEqual(captured,self.state)
        self.assertEqual(changes,db.total_changes)
    def test_incomplete_or_orphan_permissions(self):
        s=state(); s["tables"]["cloud_share_order_visibility"][0]["token_hash"]="f"*64
        with self.assertRaises(ValueError): m.seal(s,KEY,NS)
        s=state(); del s["tables"]["cloud_share_tokens"][0]["show_images"]
        with self.assertRaises(ValueError): m.seal(s,KEY,NS)


    def test_prepared_policy_keeps_revocations_and_signing_identity(self):
        import copy
        dest=copy.deepcopy(self.state);dest["source_target"]="TIDB3"
        dest["tables"]["cloud_share_tokens"][0]["access_count"]=99
        proof=m.recovery_proof(dest,backup=self.state)
        self.assertTrue(proof["backup_verified"])
        self.assertEqual(proof["policy_sha256"],m.policy_digest(self.state))
        self.assertEqual(m.recovery_proof(dest,expected_digest=proof["policy_sha256"])["policy_sha256"],proof["policy_sha256"])
        for table,field,value in [("cloud_share_tokens","status","revoked"),
                                  ("cloud_share_tokens","show_images",1),
                                  ("cloud_share_order_visibility","show_logistics",1),
                                  ("cloud_share_link_keys","signing_key","f"*64)]:
            bad=copy.deepcopy(dest);bad["tables"][table][0][field]=value
            with self.assertRaises(ValueError): m.recovery_proof(bad,backup=self.state)
            with self.assertRaises(ValueError): m.recovery_proof(bad,expected_digest=proof["policy_sha256"])

    def test_policy_proof_same_target_and_missing_rows_refused(self):
        import copy
        with self.assertRaises(ValueError): m.recovery_proof(self.state,backup=self.state)
        dest=copy.deepcopy(self.state);dest["source_target"]="TIDB3"
        dest["tables"]["cloud_share_tokens"].pop()
        with self.assertRaises(ValueError): m.recovery_proof(dest,backup=self.state)

    def test_active_roster_digest_matches_exact_projected_policy(self):
        import hashlib
        expected=[{"share_id":"a"*64,"customer_key":"CUSTOMER","expires_at_epoch":0,
                   "is_permanent":True,"history_scope":"current","show_images":False,
                   "show_workflow_images":True,"show_pdf_pages":True,
                   "order_visibility":{"O1":{"show_order":True,"show_images":None,
                                               "show_workflow_images":False,"show_logistics":False}}}]
        digest=hashlib.sha256(json.dumps(expected,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
        self.assertEqual(m.active_roster_digest(self.state),(digest,1))


if __name__=="__main__": unittest.main()
