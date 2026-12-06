"""One policy for ORDER wall/detail/media, exercised without real TiDB or B2."""
import ast
import copy
import json
import re
import sqlite3
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'services'


def load(filename, names, env):
    tree = ast.parse((ROOT / filename).read_text(encoding='utf-8'))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names), names
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, 'exec'), env)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = dict(customer_key='C', status='active', history_scope='current',
                           order_visibility={}, show_images=True, show_workflow_images=True,
                           show_pdf_pages=True)
        self.assets = [dict(asset_key=c*64, order_number='O1', customer_key='C', workflow_key=w,
                            sha256=c*64, object_key='web/'+c, thumb_object_key='thumb/'+c,
                            asset_type='IMAGE', customer_visible=True)
                       for c,w in [('a',''),('b','W1'),('c','W2'),('d','W3')]]
        self.order = dict(order_number='O1', order_status='ACTIVE', customer_key='C',
                          workflows=[dict(workflow_key='W1', workflow_number='O1-1', status='PRODUCTION'),
                                     dict(workflow_key='W2', status='COMPLETED', last_status_change_date='2020-01-01'),
                                     dict(workflow_key='W3', status='CANCELLED')],
                          assets=self.assets, logistics=[dict(status='ARRIVED_IQUIQUE',pickup_status='pending')],
                          documents=[])
        self.bundle = {'space': {'orders': [self.order]}}
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''
          CREATE TABLE cloud_share_tokens(token_hash,customer_key,mode,status,source_site,
            created_at,expires_at,history_scope,status_filter_mode,include_cancelled,
            show_pdf_pages,allow_report_pdf_download,show_images,show_workflow_images);
          CREATE TABLE cloud_share_order_visibility(token_hash,order_number,show_order,
            show_images,show_workflow_images,show_logistics);
        ''')
        self.db.execute('INSERT INTO cloud_share_tokens VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        ('t','C','LIVE','active',None,None,None,'current','simple',1,1,0,0,1))
        self.db.execute('INSERT INTO cloud_share_order_visibility VALUES (?,?,?,?,?,?)',
                        ('t','O1',1,1,None,0))
        self.queries=[]; self.db.set_trace_callback(self.queries.append)
        self.cache={}; self.closed=0; self.asset_queries=[]; self.cold_loads=0
        owner=self

        class Conn:
            def cursor(self): return owner.db.cursor()
            def close(self): owner.closed+=1

        services=types.ModuleType('services')
        cloud=types.ModuleType('services.order_cloud_service')
        load('order_cloud_service.py', ['_has_pending_pickup_logistics','_prepare_extra_pickup_order'], cloud.__dict__)
        self.page=types.SimpleNamespace(_space_cache={'C':self.bundle},
                                       _cache_get=lambda d,k:d.get(k), _load_page_data=self.cold_load)
        services.order_public_share_multi_b2_page=self.page
        asset=types.ModuleType('services.order_cloud_asset_service')
        asset.get_asset=self.get_asset
        ctx=patch.dict(sys.modules, {'services':services,'services.order_cloud_service':cloud,
                                    'services.order_cloud_asset_service':asset})
        ctx.start(); self.addCleanup(ctx.stop)
        self.env=dict(copy=copy,re=re,datetime=datetime,
                      _SCOPE_RANK={'current':0,'6m':1,'12m':2,'all':3},
                      _share_cache=self.cache,_SHARE_CACHE_TTL=10,
                      _cache_get=lambda d,k:d.get(k),
                      _cache_put=lambda d,k,v,ttl:d.__setitem__(k,v),
                      _ensure_share_columns=lambda:None, share_token_hash=lambda x:x,
                      get_db_connection=Conn,get_cursor=lambda c:c.cursor(),
                      get_row_dict=lambda r,c:dict(r),Response=lambda msg,status,**kw:status,
                      _error_response=lambda state:404 if state=='not_found' else 410)
        load('order_share_image_policy.py', ['source_match','bool_default','_order_override',
                                            'asset_allowed','filter_assets_in_space'], self.env)
        load('order_public_share_fast.py', ['_scope','_status_filter_mode','_parse_dt','_months_ago_first',
             '_wf_visible','_share_state','_read_order_visibility','_normalize_share_policy',
             '_resolve_share','_filter_space','_visible_asset','_asset_for_share'],self.env)

    def snapshot_loader(self):
        self.db.execute('CREATE TABLE cloud_customer_share_snapshot(customer_key, payload)')
        self.db.execute('INSERT INTO cloud_customer_share_snapshot VALUES (?,?)',
                        ('C',json.dumps(self.bundle)))
        self.queries.clear()
        services=sys.modules['services']
        fast=types.SimpleNamespace(**self.env)
        # Copying the namespace retains references to the actual shared policy cache.
        services.order_public_share_fast=fast
        self.page._space_cache={}
        self.page._token_cache={}
        self.page._TOKEN_TTL=10
        self.page._SPACE_TTL=10
        self.page._cache_put=lambda d,k,v,ttl:d.__setitem__(k,v)
        self.page.Response=self.env['Response']
        self.page._validate_share=lambda s:(dict(s),None)
        self.page._single_roundtrip_rows=lambda t:self.fail('unexpected source fallback')
        env=dict(self.env,_page=self.page,json=json,_TABLE='cloud_customer_share_snapshot',
                 _record_load_path=lambda name:None)
        load('order_customer_share_snapshot.py',['_snapshot_load_page_data','_decode_snapshot'],env)
        return env['_snapshot_load_page_data']

    def test_cold_snapshot_reuses_complete_policy_without_second_connection(self):
        loader=self.snapshot_loader()
        share,bundle,error=loader('t')
        self.assertIsNone(error)
        self.assertEqual(len(self.queries),2)
        self.assertEqual(self.closed,1)
        self.assertFalse(share['show_images'])
        self.assertTrue(share['show_workflow_images'])
        self.assertFalse(share['order_visibility']['O1']['show_logistics'])
        self.assertNotIn('snapshot_payload',share)
        policy,state=self.env['_resolve_share']('t')
        self.assertEqual(state,'active')
        self.assertEqual(policy['order_visibility'],share['order_visibility'])
        self.assertEqual(len(self.queries),2)
        self.assertNotIn('snapshot_payload',self.cache['t'][0])
        bundle['space']['orders'].clear()
        _,hot,error=loader('t')
        self.assertIsNone(error)
        self.assertEqual(hot['cache_state'],'HIT')
        self.assertEqual(len(hot['space']['orders']),1)
        self.assertEqual(len(self.queries),2)

    def test_cold_revoked_share_never_seeds_policy_or_snapshot(self):
        loader=self.snapshot_loader()
        self.db.execute("UPDATE cloud_share_tokens SET status='revoked'")
        self.queries.clear()
        _,bundle,error=loader('t')
        self.assertEqual(error,410)
        self.assertIsNone(bundle)
        self.assertEqual(self.cache,{})
        self.assertEqual(self.page._space_cache,{})
        self.assertEqual(self.closed,1)

    def test_cold_policy_failure_is_fail_closed(self):
        loader=self.snapshot_loader()
        self.db.execute('DROP TABLE cloud_share_order_visibility')
        _,bundle,error=loader('t')
        self.assertEqual(error,503)
        self.assertIsNone(bundle)
        self.assertEqual(self.cache,{})
        self.assertEqual(self.page._space_cache,{})
        self.assertEqual(self.closed,1)

    def cold_load(self,t):
        self.cold_loads+=1
        return self.policy,self.bundle,None

    def get_asset(self,key):
        self.asset_queries.append(key)
        return next((dict(a,thumb_object_key='newthumb') for a in self.assets if a['asset_key']==key),None)

    def project(self,**changes):
        return self.env['_filter_space'](copy.deepcopy(self.bundle['space']),dict(self.policy,**changes))['orders']

    def visible(self,key,**changes):
        return self.env['_visible_asset'](self.bundle,dict(self.policy,**changes),key*64)

    def auth(self,key):
        self.env['_resolve_share']=lambda token:(self.policy,'active')
        return self.env['_asset_for_share']('t',key*64)

    def test_policy_single_read(self):
        p,state=self.env['_resolve_share']('t')
        self.assertEqual(state,'active')
        self.assertEqual(len(self.queries),2)
        self.assertFalse(p['include_cancelled'])
        self.assertFalse(p['order_visibility']['O1']['show_logistics'])
        self.assertTrue(p['order_visibility']['O1']['show_images'])
        p['order_visibility']['O1']['show_order']=False
        cached,_=self.env['_resolve_share']('t')
        self.assertTrue(cached['order_visibility']['O1']['show_order'])
        self.assertEqual(len(self.queries),2)
        self.assertEqual(self.closed,1)

    def test_expired_cache(self):
        self.cache['t']=(dict(self.policy,expires_at='2000-01-01'),'active')
        self.assertEqual(self.env['_resolve_share']('t')[1],'expired')
        self.assertEqual(self.queries,[])

    def test_revoked_cache(self):
        self.cache['t']=(dict(self.policy,status='revoked'),'active')
        self.assertEqual(self.env['_resolve_share']('t')[1],'revoked')

    def test_unknown_policy(self):
        self.assertEqual(self.env['_resolve_share']('unknown'),(None,'not_found'))

    def test_scope(self):
        self.assertEqual([a['asset_key'][0] for a in self.project()[0]['assets']],['a','b'])
        self.assertEqual([a['asset_key'][0] for a in self.project(history_scope='all')[0]['assets']],['a','b','c'])

    def test_override_can_enable(self):
        self.assertIsNotNone(self.visible('a',show_images=False,order_visibility={'O1':{'show_images':True}}))

    def test_override_can_disable(self):
        self.assertIsNone(self.visible('a',order_visibility={'O1':{'show_images':False}}))
        self.assertIsNotNone(self.visible('b',order_visibility={'O1':{'show_images':False}}))

    def test_hidden_order(self):
        self.assertEqual(self.project(order_visibility={'O1':{'show_order':False}}),[])
        self.assertIsNone(self.visible('a',order_visibility={'O1':{'show_order':False}}))

    def test_logistics_hidden(self):
        self.assertEqual(self.project(order_visibility={'O1':{'show_logistics':False}})[0]['logistics'],[])
        self.assertTrue(self.order['logistics'])

    def test_old_pickup_exception(self):
        self.order['workflows']=self.order['workflows'][1:2]
        self.assertTrue(self.project()[0]['extra_pickup_only'])
        self.assertEqual(self.project(order_visibility={'O1':{'show_logistics':False}}),[])

    def test_cancelled_order(self):
        self.order['order_status']='CANCELLED'
        self.assertIsNone(self.visible('a'))
        self.assertEqual(self.project(),[])

    def test_image_source(self):
        self.order.update(image_sources_authoritative=True,
                          image_sources=[dict(workflow_key='',sha256='a'*64,uploaded_at_epoch=1)])
        self.assertIsNone(self.visible('b'))
        self.assertIsNotNone(self.visible('a'))

    def test_hidden_asset(self):
        self.assets[0]['customer_visible']=False
        self.assertIsNone(self.visible('a'))

    def test_pdf_pages(self):
        self.order['documents']=[{'workflow_key':'W1','pages':[{'sha256':'b'*64}]}]
        self.assertIsNone(self.visible('b',show_pdf_pages=False))
        self.assertEqual(self.visible('b')['asset_kind'],'PDF_PAGE')

    def test_media_ownership(self):
        self.assets[0]['customer_key']='D'
        self.assertIsNone(self.visible('a'))

    def test_memory_media(self):
        _,a,e=self.auth('a')
        self.assertEqual(a['thumb_object_key'],'thumb/a')
        self.assertIsNone(e)
        self.assertEqual(self.asset_queries,[])
        self.assertEqual(self.cold_loads,0)

    def test_cold_media(self):
        self.page._space_cache.clear()
        _,a,e=self.auth('a')
        self.assertIsNotNone(a)
        self.assertIsNone(e)
        self.assertEqual(self.cold_loads,1)

    def test_hidden_media_no_fallback(self):
        self.policy['order_visibility']={'O1':{'show_order':False}}
        _,a,e=self.auth('a')
        self.assertIsNone(a)
        self.assertEqual(e,404)
        self.assertEqual(self.asset_queries,[])

    def test_thumb_legacy_enrichment(self):
        self.assets[0].pop('thumb_object_key')
        _,a,e=self.auth('a')
        self.assertEqual(a['thumb_object_key'],'newthumb')
        self.assertIsNone(e)
        self.assertEqual(len(self.asset_queries),1)

    def test_thumb_identity_mismatch(self):
        self.assets[0].pop('thumb_object_key')
        sys.modules['services.order_cloud_asset_service'].get_asset=lambda key:dict(self.assets[0],object_key='WRONG')
        _,a,e=self.auth('a')
        self.assertIsNone(a)
        self.assertEqual(e,404)

    def test_no_snapshot_mutation(self):
        before=copy.deepcopy(self.bundle)
        self.visible('a',show_images=False)
        self.auth('b')
        self.assertEqual(self.bundle,before)


if __name__=='__main__':
    unittest.main()
