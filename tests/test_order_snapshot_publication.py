"""Isolated source-level characterization, no live TiDB/B2/Flask startup."""
import ast
import copy
from pathlib import Path
import sqlite3
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'services'


def load_functions(filename, names, env):
    source = (ROOT / filename).read_text(encoding='utf-8')
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name in names]
    if len(nodes) != len(names):
        raise AssertionError((filename, names))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, 'exec'), env)
    return env


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.bundle = {'space': {'orders': ['O1']}}
        self.locks = {}
        self.progress = {}
        self.slots = threading.BoundedSemaphore(2)
        self.memory = {}
        def cache_put(cache, key, value, ttl):
            self.trace.append(('hot', key)); cache[key] = value
        page = types.SimpleNamespace(_space_cache=self.memory, _cache_put=cache_put)
        self.hot = load_functions('order_customer_share_hot_cache.py', ['_cache_space'],
                                  dict(copy=copy, _page=page, _SPACE_TTL=86400))
        self.html = load_functions('order_share_render_cache.py', ['refresh_customer_html'], dict(
            _APP=object(), _TEMPLATE_HASH='hash',
            invalidate_customer_html_cache=lambda k, **kw: self.trace.append(('purge', k, kw)),
            _db_shares=lambda k: self.trace.append(('scope', k)) or [{'token_hash':'a'}, {'token_hash':'b'}],
            _build_variant=lambda s, bundle: self.trace.append(('html', s['token_hash'])) or True))
        def invalidate(k):
            self.trace.append(('invalidate', k)); self.memory.pop(k, None)
        def drop(k):
            self.assertTrue(self.locks[k].locked()); self.trace.append(('covers', k))
        def refresh(k, bundle):
            self.assertTrue(self.locks[k].locked())
            return self.html['refresh_customer_html'](k, bundle)
        services = types.ModuleType('services')
        services.order_customer_share_hot_cache = types.SimpleNamespace(_cache_space=self.hot['_cache_space'])
        services.order_share_direct_cover_cache = types.SimpleNamespace(_drop_customer=drop)
        services.order_share_render_cache = types.SimpleNamespace(refresh_customer_html=refresh)
        ctx = patch.dict(sys.modules, {'services': services}); ctx.start(); self.addCleanup(ctx.stop)
        self.snap = load_functions('order_customer_share_snapshot.py', ['rebuild_snapshot','_publish_snapshot'], dict(
            threading=threading, time=time, _TIMER_LOCK=threading.Lock(), _BUILD_LOCKS=self.locks,
            _BUILD_SLOTS=self.slots, _BUILD_PROGRESS=self.progress,
            _build_bundle=lambda k: self.bundle,
            _persist_snapshot=lambda k, b: self.trace.append(('persist', k)),
            _invalidate_local_cache=invalidate))

    def test_cache_fill_is_memory_only_and_copies(self):
        self.hot['_cache_space']('A', self.bundle)
        self.assertEqual(self.trace, [('hot','A')])
        self.memory['A']['space']['orders'].append('O2')
        self.assertEqual(self.bundle['space']['orders'], ['O1'])

    def test_commit_publishes_under_lock_once(self):
        self.assertEqual(self.snap['rebuild_snapshot']('A'), self.bundle)
        self.assertEqual(self.trace, [('persist','A'),('invalidate','A'),('covers','A'),
            ('purge','A',{'purge_persisted':True}),('scope','A'),('html','a'),('html','b'),('hot','A')])
        self.assertEqual(self.progress['A']['html_cache'], {'state':'memory_prepared','variants':2,'prepared':2})
        self.assertFalse(self.locks['A'].locked())
        self.assertEqual(self.slots._value, 2)

    def test_empty_snapshot_clears_derived_cache(self):
        self.memory['A'] = self.bundle
        self.bundle = None
        self.assertIsNone(self.snap['rebuild_snapshot']('A'))
        self.assertNotIn('A', self.memory)
        self.assertEqual(self.trace, [('persist','A'),('invalidate','A'),('covers','A'),('purge','A',{'purge_persisted':True})])
        self.assertEqual(self.progress['A']['html_cache']['state'], 'empty')

    def test_persist_failure_never_publishes(self):
        def fail(k,b): raise RuntimeError('TiDB unavailable')
        self.snap['_persist_snapshot'] = fail
        with self.assertRaises(RuntimeError): self.snap['rebuild_snapshot']('A')
        self.assertEqual(self.trace, [])
        self.assertFalse(self.locks['A'].locked())
        self.assertEqual(self.slots._value, 2)

    def test_html_query_failure_does_not_rebuild_snapshot(self):
        def fail(k): raise RuntimeError('quota')
        self.html['_db_shares'] = fail
        self.assertEqual(self.snap['rebuild_snapshot']('A'), self.bundle)
        self.assertEqual(self.trace.count(('persist','A')), 1)
        self.assertEqual(self.progress['A']['html_cache'], {'state':'deferred','reason':'RuntimeError'})
        self.assertEqual(self.progress['A']['stage'], 'complete')  # SQL snapshot only, not WEB parity

    def test_partial_prerender_is_deferred(self):
        self.html['_build_variant'] = lambda s,bundle: s['token_hash']=='a'
        self.snap['rebuild_snapshot']('A')
        self.assertEqual(self.progress['A']['html_cache'], {'state':'deferred','variants':2,'prepared':1})

    def test_renderer_not_ready_still_purges(self):
        self.html['_APP'] = None
        self.snap['rebuild_snapshot']('A')
        self.assertIn(('purge','A',{'purge_persisted':True}), self.trace)
        self.assertNotIn(('scope','A'), self.trace)
        self.assertEqual(self.progress['A']['html_cache']['state'], 'deferred')

    def test_blank_customer_no_io(self):
        self.assertIsNone(self.snap['rebuild_snapshot'](' '))
        self.assertEqual(self.trace, [])


class ScopedPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:'); self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
          CREATE TABLE cloud_share_tokens(token_hash,customer_key,mode,status,source_site,created_at,
            expires_at,history_scope,status_filter_mode,include_cancelled,show_pdf_pages,
            allow_report_pdf_download,show_images,show_workflow_images);
          CREATE TABLE cloud_share_order_visibility(token_hash,order_number,show_order,show_images,show_workflow_images,show_logistics);
          INSERT INTO cloud_share_tokens VALUES
            ('a','A','LIVE','active',NULL,NULL,NULL,'current','simple',0,0,0,0,1),
            ('b','A','LIVE','active',NULL,NULL,NULL,'all','full',0,1,1,1,0),
            ('c','B','LIVE','active',NULL,NULL,NULL,'current','simple',0,1,0,1,1),
            ('d','A','LIVE','revoked',NULL,NULL,NULL,'current','simple',0,1,0,1,1),
            ('e','A','LIVE','active',NULL,NULL,'expired','current','simple',0,1,0,1,1);
          INSERT INTO cloud_share_order_visibility VALUES
            ('a','O1',0,0,0,0),('b','O1',1,1,1,1),('c','O2',0,0,0,0),('d','O3',0,0,0,0);
        ''')
        self.sql=[]; self.closed=0; self.db.set_trace_callback(self.sql.append)
        owner=self
        class Conn:
            def cursor(self): return owner.db.cursor()
            def close(self): owner.closed+=1
        page=types.SimpleNamespace(_validate_share=lambda row: (row, 'expired' if row.get('expires_at')=='expired' else None))
        self.env=load_functions('order_share_render_cache.py',['_db_shares'],dict(
            get_db_connection=Conn,get_cursor=lambda c:c.cursor(),get_row_dict=lambda r,c:dict(r),_page=page))

    def test_scope_isolated_two_queries(self):
        rows=self.env['_db_shares']('A'); by={r['token_hash']:r for r in rows}
        self.assertEqual(set(by),{'a','b'})
        self.assertEqual(len(self.sql),2)
        self.assertTrue(all("s.customer_key='A'" in sql for sql in self.sql))
        self.assertEqual(self.closed,1)
        self.assertFalse(by['a']['order_visibility']['O1']['show_order'])
        self.assertTrue(by['b']['order_visibility']['O1']['show_order'])
        self.assertEqual(by['a']['show_images'],0)
        self.assertEqual(by['b']['show_workflow_images'],0)
        self.assertEqual(by['b']['history_scope'],'all')

    def test_startup_keeps_all_active_valid_shares(self):
        self.assertEqual({r['token_hash'] for r in self.env['_db_shares']()}, {'a','b','c'})
        self.assertEqual(len(self.sql),2)

    def test_blank_scope_does_not_scan_all(self):
        self.assertEqual(self.env['_db_shares'](' '),[])
        self.assertEqual(self.sql,[])

    def test_scoped_failure_is_not_an_empty_customer(self):
        self.db.execute('DROP TABLE cloud_share_order_visibility')
        with self.assertRaises(sqlite3.OperationalError): self.env['_db_shares']('A')
        self.assertEqual(self.closed,1)
        self.assertEqual(self.env['_db_shares'](),[])  # original startup fallback


if __name__=='__main__': unittest.main()
