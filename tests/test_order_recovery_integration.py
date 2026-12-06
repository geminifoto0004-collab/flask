"""Cross-module acceptance with the original share tokens, isolated SQL and Flask HTTP.

This deliberately does not import the production app or connect to TiDB/B2.
The fixture supplies storage adapters and a small wall, not the real Jinja UI.
"""
import ast
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import unittest
from flask import Flask, Response, request, jsonify
from test_order_share_recovery_bundle import m, KEY, NS, NOW, state, make_conn
from test_order_share_policy import load

ROOT = Path(__file__).resolve().parents[1]

def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

class IntegratedRecovery(unittest.TestCase):
    def setUp(self):
        source = state()
        source["tables"]["cloud_share_tokens"][0]["show_images"] = 1
        # Compute the original links using the genuine signed-token functions.
        links = module("original_links", "services/order_share_links.py")
        links._KEY = bytes.fromhex(source["tables"]["cloud_share_link_keys"][0]["signing_key"])
        self.active = links.share_link_token("a"*64)
        self.revoked = links.share_link_token("b"*64)
        self.expired = links.share_link_token("c"*64)
        envelope = m.seal(source, KEY, NS)
        conn, db = make_conn("TIDB3")
        self.addCleanup(conn.close)
        m.restore_empty(conn, lambda c:c.cursor(), lambda r,c:dict(r), envelope, KEY, NS,
                        expected_target="TIDB3", confirmed_sha256=envelope["sha256"],
                        offline_confirmed=True, now=NOW+10)
        restored = m.read_state(conn, lambda c:c.cursor(), lambda r,c:dict(r), NS, now=NOW+10)
        self.assertTrue(m.recovery_proof(restored, backup=source)["backup_verified"])
        new_links = module("restored_links", "services/order_share_links.py")
        # Use only the restored signing key, never the source connection.
        new_links._KEY = bytes.fromhex(db.execute("SELECT signing_key FROM cloud_share_link_keys").fetchone()[0])
        self.assertEqual(new_links.share_link_token("a"*64), self.active)
        db.executescript("""
            CREATE TABLE cloud_customer_share_snapshot(customer_key PRIMARY KEY,payload,updated_at);
            CREATE TABLE cloud_orders(customer_key,active,order_status);
            INSERT INTO cloud_orders VALUES ('CUSTOMER',1,'ACTIVE');
        """)
        self.db = db
        self.raw = {"orders":[{"order_number":"O1","order_status":"ACTIVE","customer_key":"CUSTOMER",
                    "workflows":[{"workflow_number":"O1-1","workflow_key":"W1","status":"PRODUCTION"}],
                    "assets":[{"asset_key":"e"*64,"customer_visible":True,"object_key":"new-original",
                               "sha256":"f"*64,"storage_backend":"b2_3","workflow_key":"",
                               "asset_type":"IMAGE"}],
                    "logistics":[{"status":"ARRIVED_IQUIQUE","pickup_status":"pending"}],"documents":[]}]}
        self.db.execute("INSERT INTO cloud_customer_share_snapshot VALUES (?,?,?)",
                        ("CUSTOMER",json.dumps({"space":self.raw}),"2026-12-03"))
        self.db.commit()
        class ReadConn:
            active_target = "TIDB3"
            def cursor(self): return db.cursor()
            def close(self): pass
        self.cache = {}
        env = dict(copy=copy,re=re,datetime=datetime,json=json,
                   _SCOPE_RANK={"current":0,"6m":1,"12m":2,"all":3},
                   _share_cache=self.cache,_SHARE_CACHE_TTL=10,
                   _cache_get=lambda d,k:d.get(k),_cache_put=lambda d,k,v,ttl:d.__setitem__(k,v),
                   _ensure_share_columns=lambda:None,share_token_hash=new_links.share_token_hash,
                   get_db_connection=ReadConn,get_cursor=lambda c:c.cursor(),get_row_dict=lambda r,c:dict(r))
        load("order_share_image_policy.py",["source_match","bool_default","_order_override","asset_allowed","filter_assets_in_space"],env)
        load("order_public_share_fast.py",["_scope","_status_filter_mode","_parse_dt","_months_ago_first","_wf_visible","_share_state","_read_order_visibility","_normalize_share_policy","_resolve_share","_filter_space","_visible_asset"],env)
        load("order_cloud_customer_reconcile.py",["_snapshot_manifest","_snapshot_batch"],env)
        self.env=env
        evidence=module("html_evidence","services/order_share_html_evidence.py")
        app=Flask(__name__)
        @app.after_request
        def audit(response):
            return evidence.apply_html_audit_evidence(request,response)
        @app.get("/share/<token>")
        def wall(token):
            share,status=env["_resolve_share"](token)
            if status!="active":return Response("Unavailable",410)
            row=db.execute("SELECT payload FROM cloud_customer_share_snapshot WHERE customer_key=?",
                           (share["customer_key"],)).fetchone()
            visible=env["_filter_space"](json.loads(row[0])["space"],share)
            return Response("<html>"+json.dumps(visible,sort_keys=True)+"</html>",mimetype="text/html")
        self.client=app.test_client()
    def request(self,token,nonce="1"*32,etag=None):
        h={"X-Order-Audit-Version":"1","X-Order-Audit-Nonce":nonce}
        if etag:h["If-None-Match"]=etag
        return self.client.get("/share/"+token,headers=h)
    def test_original_url_policy_manifest_and_http_304(self):
        manifest=self.env["_snapshot_batch"](["CUSTOMER"])
        self.assertEqual(manifest["tidb_workflow_target"],"TIDB3")
        self.assertEqual(manifest["snapshot_batch"][0]["snapshot_card_keys"],["O1-1"])
        first=self.request(self.active)
        self.assertEqual(first.status_code,200)
        self.assertIn(b"O1-1",first.data)
        self.assertIn(b'"logistics": []',first.data)
        self.assertEqual(first.headers["X-Order-Audit-HTML-SHA256"],hashlib.sha256(first.data).hexdigest())
        second=self.request(self.active,"2"*32,first.headers["ETag"])
        self.assertEqual(second.status_code,304)
        self.assertEqual(second.data,b"")
        self.assertEqual(second.headers["X-Order-Audit-Nonce"],"2"*32)
    def test_changed_snapshot_forces_200(self):
        first=self.request(self.active)
        self.raw["orders"][0]["workflows"][0]["status"]="SAMPLING"
        self.db.execute("UPDATE cloud_customer_share_snapshot SET payload=?",(json.dumps({"space":self.raw}),))
        second=self.request(self.active,"2"*32,first.headers["ETag"])
        self.assertEqual(second.status_code,200)
        self.assertIn(b"SAMPLING",second.data)
    def test_revoked_and_expired_never_issue_success_evidence(self):
        first=self.request(self.active)
        for token in (self.revoked,self.expired):
            result=self.request(token,"2"*32,first.headers["ETag"])
            self.assertEqual(result.status_code,410)
            self.assertNotIn("X-Order-Audit-HTML-SHA256",result.headers)
        self.db.execute("UPDATE cloud_share_tokens SET status='revoked' WHERE token_hash=?",("a"*64,))
        self.cache.clear() # simulate a fresh worker after revocation
        self.assertEqual(self.request(self.active,"3"*32,first.headers["ETag"]).status_code,410)

if __name__=="__main__":unittest.main()
