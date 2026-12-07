"""Revision-only polling contract, using real SQL shape against a tiny test DB."""
import hashlib
import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

spec=importlib.util.spec_from_file_location("guest_session",Path(__file__).resolve().parents[1]/"services/order_guest_session.py")
session=importlib.util.module_from_spec(spec)
spec.loader.exec_module(session)

class SessionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        self.db.create_function("SHA2",2,lambda value,bits:session.snapshot_digest(value) if value is not None else None)
        self.db.executescript("""
        CREATE TABLE cloud_share_tokens(token_hash,customer_key,mode,status,source_site,expires_at,
          history_scope,status_filter_mode,include_cancelled,show_pdf_pages,
          allow_report_pdf_download,show_images,show_workflow_images);
        CREATE TABLE cloud_customer_share_snapshot(customer_key,payload);
        INSERT INTO cloud_share_tokens VALUES('t','C','LIVE','active','CN',NULL,'all','simple',0,1,0,1,1);
        INSERT INTO cloud_customer_share_snapshot VALUES('C','{"orders":[]}');
        """)
        self.policy={}
        self.queries=[]
        self.db.set_trace_callback(self.queries.append)
        self.closed=0
        owner=self
        class Conn:
            def cursor(self):return owner.db.cursor()
            def close(self):owner.closed+=1
        def normalize(s):
            for key in ('include_cancelled','show_pdf_pages','allow_report_pdf_download','show_images','show_workflow_images'):
                s[key]=bool(s[key])
        self.fast=types.SimpleNamespace(_ensure_share_columns=lambda:None,
            _share_state=lambda s:('not_found' if not s else 'revoked' if s['status']!='active' else 'active'),
            _read_order_visibility=lambda cur,key:dict(self.policy),_normalize_share_policy=normalize)
        class Reply:
            def __init__(self,payload):self.payload=payload;self.headers={};self.status_code=200
        modules={'flask':types.SimpleNamespace(jsonify=Reply),
          'database':types.SimpleNamespace(get_db_connection=Conn,get_cursor=lambda c:c.cursor(),get_row_dict=lambda r,c:dict(r)),
          'services':types.SimpleNamespace(order_public_share_fast=self.fast),
          'services.order_share_links':types.SimpleNamespace(share_token_hash=lambda t:t)}
        p=patch.dict(sys.modules,modules);p.start();self.addCleanup(p.stop)
    def test_same_revision_and_no_payload_return(self):
        a=session.read_state('t');b=session.read_state('t')
        self.assertEqual(a.status_code,200)
        self.assertEqual(a.payload,b.payload)
        self.assertEqual(set(a.payload),{'ok','revision'})
        self.assertEqual(self.closed,2)
        self.assertIn('SHA2(p.payload,256)',self.queries[0])
        self.assertEqual(a.headers['Cache-Control'],'no-store, max-age=0')
        row=dict(self.db.execute('SELECT * FROM cloud_share_tokens').fetchone())
        row['order_visibility']={}
        self.fast._normalize_share_policy(row)
        self.assertEqual(a.payload['revision'],session.revision(row,session.snapshot_digest('{"orders":[]}')))
    def test_payload_and_permission_changes_change_revision(self):
        a=session.read_state('t').payload['revision']
        self.db.execute("UPDATE cloud_customer_share_snapshot SET payload='new'")
        b=session.read_state('t').payload['revision']
        self.assertNotEqual(a,b)
        self.policy={'O1':{'show_images':False}}
        self.assertNotEqual(b,session.read_state('t').payload['revision'])
    def test_revoked_missing_and_failed_are_not_authorized(self):
        self.assertEqual(session.read_state('unknown').status_code,404)
        self.db.execute("UPDATE cloud_share_tokens SET status='revoked'")
        self.assertEqual(session.read_state('t').status_code,410)
        self.db.execute('DROP TABLE cloud_customer_share_snapshot')
        r=session.read_state('t')
        self.assertEqual(r.status_code,503)
        self.assertFalse(r.payload['ok'])

if __name__=='__main__':unittest.main()
