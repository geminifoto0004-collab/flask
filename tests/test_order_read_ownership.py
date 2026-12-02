"""Characterize the live metadata readers without importing Flask or contacting B2."""
import ast
import re
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'services'
PATCH = 'order_share_thumb_metadata_patch.py'


def load_reader(owner, name, legacy, env):
    # On the baseline the startup assignment makes the legacy definition effective.
    patch_source = (ROOT / PATCH).read_text(encoding='utf-8')
    source = patch_source if re.search(r'\w+\.' + name + r'\s*=\s*' + legacy + r'\b', patch_source) else (ROOT / owner).read_text(encoding='utf-8')
    selected = legacy if source is patch_source else name
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == selected)
    exec(compile(ast.Module(body=[node], type_ignores=[]), owner, 'exec'), env)
    return env[selected]


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        CREATE TABLE cloud_orders(order_number, customer_key, customer_name, order_status, order_date,
          expected_delivery_date, production_type, product_name, product_code, pattern_code, quantity,
          source_site, updated_at, render_payload, active);
        CREATE TABLE cloud_assets(asset_key, customer_key, order_number, workflow_key, asset_type,
          sha256, object_key, storage_backend, content_type, file_size, display_name, thumb_object_key,
          thumb_sha256, thumb_content_type, thumb_file_size, source_site, updated_at, created_at,
          active, customer_visible);
        INSERT INTO cloud_orders(order_number,customer_key,order_status,active) VALUES
          ('O1','C','ACTIVE',1),('O2','C','CANCELLED',1),('O3','C','ACTIVE',0),('O4','D','ACTIVE',1);
        ''')
        for ch, customer, order, active, visible in [('a','C','O1',1,1),('b','C','O1',1,0),('c','C','O2',1,1),('d','C','O3',1,1),('e','D','O4',1,1),('f','C','O1',0,1)]:
            self.db.execute('INSERT INTO cloud_assets(asset_key,customer_key,order_number,active,customer_visible,thumb_object_key) VALUES(?,?,?,?,?,?)', (ch*64,customer,order,active,visible,'thumb-'+ch))
        self.calls = []
        self.sql = []
        self.closed = 0
        class Conn:
            def cursor(inner): return self.db.cursor()
            def close(inner): self.closed += 1
        self.db.set_trace_callback(self.sql.append)
        recover = lambda c: self.calls.append(('recover',c))
        queue = lambda c: self.calls.append(('queue',c))
        module = types.ModuleType('services.order_share_thumb_metadata_patch')
        module._safe_recover_customer_assets = recover
        module._queue_customer_asset_recovery = queue
        self.modules = patch.dict(sys.modules, {'services.order_share_thumb_metadata_patch':module})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.addCleanup(self.db.close)
        env = dict(re=re, get_db_connection=Conn, get_cursor=lambda c:c.cursor(), get_row_dict=lambda r,c:dict(r), _safe_recover_customer_assets=recover, _queue_customer_asset_recovery=queue)
        self.list_assets = load_reader('order_cloud_asset_service.py','list_customer_assets','_list_customer_assets',env.copy())
        self.get_asset = load_reader('order_cloud_asset_service.py','get_asset','_get_asset',env.copy())
        self.snapshot = load_reader('order_customer_share_snapshot.py','_load_build_rows','_load_build_rows',env.copy())

    def test_list_preserves_visibility_and_recovery(self):
        rows = self.list_assets('C')
        self.assertEqual({r['asset_key'] for r in rows}, {ch*64 for ch in 'acd'})
        self.assertEqual(self.calls,[('recover','C')])
        self.assertEqual(len(self.sql),1)
        self.assertEqual(self.closed,1)
        self.assertEqual(next(r for r in rows if r['asset_key']=='a'*64)['thumb_object_key'],'thumb-a')

    def test_get_visible_thumb(self):
        self.assertEqual(self.get_asset('A'*64)['thumb_object_key'],'thumb-a')
        self.assertEqual(self.calls,[])
        self.assertEqual(len(self.sql),1)
        self.assertEqual(self.closed,1)

    def test_hidden_inactive_and_missing_assets(self):
        for key in ['b'*64,'f'*64,'0'*64]: self.assertIsNone(self.get_asset(key))
        self.assertEqual(self.closed,3)

    def test_invalid_key_uses_no_io(self):
        self.assertIsNone(self.get_asset('bad'))
        self.assertEqual(self.sql,[])
        self.assertEqual(self.closed,0)

    def test_snapshot_scope_and_two_reads(self):
        orders, assets = self.snapshot('C')
        self.assertEqual([r['order_number'] for r in orders],['O1'])
        self.assertEqual([r['asset_key'] for r in assets],['a'*64])
        self.assertEqual(assets[0]['thumb_object_key'],'thumb-a')
        self.assertEqual(self.calls,[('queue','C')])
        self.assertEqual(len(self.sql),2)
        self.assertEqual(self.closed,1)

    def test_snapshot_empty(self):
        self.assertEqual(self.snapshot('unknown'),([],[]))
        self.assertEqual(self.calls,[('queue','unknown')])
        self.assertEqual(self.closed,1)

    def test_failure_propagates_and_closes(self):
        self.db.execute('DROP TABLE cloud_assets')
        with self.assertRaises(sqlite3.OperationalError): self.snapshot('C')
        self.assertEqual(self.closed,1)


if __name__ == '__main__': unittest.main()
