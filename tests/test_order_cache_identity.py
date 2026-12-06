"""Cache identity and stale-worker regression tests; no live DB or B2."""
import ast
import copy
import hashlib
import json
import threading
import time
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / 'services'


def load(filename, names, env):
    tree = ast.parse((ROOT / filename).read_text(encoding='utf-8'))
    selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(selected) == len(names), names
    exec(compile(ast.Module(body=selected, type_ignores=[]), filename, 'exec'), env)
    return env


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.share = dict(token_hash='a'*64, customer_key='A', history_scope='current',
                          order_visibility={}, status='active', expires_at=None)
        self.old = {'customer': {'customer_name':'A'}, 'orders': [{'order_number':'O1',
                    'workflows':[{'status':'PRODUCTION'}], 'assets':[]}]}
        self.new = copy.deepcopy(self.old)
        self.new['orders'][0]['workflows'][0]['status'] = 'COMPLETED'
        self.memory = {}; self.persisted = {}; self.calls = []; self.covers = []
        self.env = dict(hashlib=hashlib,json=json,copy=copy,traceback=traceback,
                        _TEMPLATE_HASH='template',_TEMPLATE='wall',_TOKEN_PLACEHOLDER='PLACEHOLDER',
                        _HTML=self.memory,_HTML_CUSTOMERS={},_LOCK=threading.RLock(),_APP=object(),
                        _load_one_persisted=lambda share,*,key:self.persisted.get(key),
                        _ORIGINAL_RENDER_TEMPLATE=self.render,
                        _inject_direct_cover_urls=self.inject,
                        _fast=SimpleNamespace(_filter_space=lambda space,share: None),
                        _render_skeleton=lambda app,share,bundle:self.render('wall',space=bundle['space'],share_token='PLACEHOLDER'),
                        _persist=lambda share,html,*,key:self.persisted.__setitem__(key,html))
        load('order_share_render_cache.py', ['_share_variant','_variant_key','_memory_put',
             '_cached_render_template','_build_variant'], self.env)

    def render(self, template, *args, **kwargs):
        self.calls.append(kwargs)
        return kwargs.get('share_token','') + ':' + json.dumps(kwargs.get('space'),sort_keys=True)

    def inject(self, html, token, space):
        self.covers.append(space)
        return html

    def key(self, space, share=None):
        return self.env['_variant_key'](share or self.share, space)

    def request(self, space, share=None):
        return self.env['_cached_render_template']('wall',share_token='TOKEN',
                    share=share or self.share,space=space)

    def test_same_content_has_same_key(self):
        self.assertEqual(self.key(self.old),self.key(copy.deepcopy(self.old)))

    def test_content_changes_key(self):
        self.assertNotEqual(self.key(self.old),self.key(self.new))
        for field, value in [('assets',[{'sha256':'new'}]),('logistics',[{'pickup_status':'picked_up'}])]:
            modified=copy.deepcopy(self.old); modified['orders'][0][field]=value
            self.assertNotEqual(self.key(self.old),self.key(modified))

    def test_empty_snapshot_cannot_reuse_old_wall(self):
        self.persisted[self.key(self.old)]='PLACEHOLDER:old'
        self.assertNotIn(':old',self.request({'customer':{},'orders':[]}))

    def test_late_old_persisted_or_memory_fill_cannot_match_new_key(self):
        self.persisted[self.key(self.old)]='PLACEHOLDER:old'
        result=self.request(self.new)
        self.assertIn('COMPLETED',result); self.assertNotIn(':old',result)
        self.env['_memory_put'](self.share,'PLACEHOLDER:late-old',key=self.key(self.old))
        self.assertEqual(self.request(self.new),result)
        self.assertEqual(len(self.calls),1)

    def test_different_share_policy_expiry_and_token(self):
        for changes in [{'order_visibility':{'O1':{'show_order':False}}},
                        {'expires_at':'2027-01-01'}, {'token_hash':'b'*64},
                        {'show_workflow_images':False}]:
            self.assertNotEqual(self.key(self.old),self.key(self.old,dict(self.share,**changes)))

    def test_missing_policy_cannot_cache(self):
        share=dict(self.share); del share['order_visibility']
        self.assertEqual(self.key(self.old,share),'')
        self.request(self.old,share)
        self.assertEqual(self.memory,{})

    def test_hit_uses_request_space_for_signed_covers(self):
        self.env['_memory_put'](self.share,'PLACEHOLDER:new',key=self.key(self.new))
        self.assertEqual(self.request(self.new),'TOKEN:new')
        self.assertEqual(self.covers[-1],self.new)
        self.assertEqual(self.calls,[])

    def test_request_miss_does_not_read_persisted_html(self):
        self.env['_load_one_persisted']=lambda *args,**kwargs:self.fail('visitor queried TiDB HTML')
        result=self.request(self.new)
        self.assertIn('COMPLETED',result)
        self.assertEqual(self.request(self.new),result)
        self.assertEqual(len(self.calls),1)

    def test_request_miss_does_not_write_persisted_html(self):
        self.request(self.new)
        self.assertEqual(self.persisted,{})

    def test_publish_hashes_exact_filtered_space(self):
        def filter_space(space,share):
            space['orders']=[]
        self.env['_fast']._filter_space=filter_space
        self.assertTrue(self.env['_build_variant'](self.share,{'space':self.old}))
        filtered=copy.deepcopy(self.old); filtered['orders']=[]
        self.assertIn(self.key(filtered),self.persisted)
        self.assertNotIn(self.key(self.old),self.persisted)
        self.assertEqual(len(self.old['orders']),1)

    def test_content_cache_bounded(self):
        for i in range(520):
            self.env['_memory_put'](self.share,str(i),key=str(i))
        self.assertEqual(len(self.memory),512)
        self.assertNotIn('0',self.memory)


class PolicyStateTests(unittest.TestCase):
    def setUp(self):
        self.share={'customer_key':'A','status':'active'}
        self.bundle={'space':{'orders':[]}}
        self.state='active'; self.resolved=dict(self.share)
        self.env=dict(copy=copy,Response=lambda msg,status,**kw:status,
                      _BASE_LOAD=lambda token:(self.share,self.bundle,None),
                      _settings=lambda token:{},
                      _fast=SimpleNamespace(_resolve_share=lambda token:(self.resolved,self.state),
                                            _error_response=lambda state:410 if state!='not_found' else 404),
                      _filter_assets_in_space=lambda space,settings: None)
        load('order_share_image_source_patch.py',['_load_page'],self.env)

    def test_revoked_and_expired_policy_cannot_render(self):
        for state in ['revoked','expired','not_found']:
            self.state=state
            _,bundle,error=self.env['_load_page']('TOKEN')
            self.assertIsNone(bundle); self.assertIn(error,[404,410])

    def test_wrong_customer_cannot_render(self):
        self.resolved={'customer_key':'B'}
        _,bundle,error=self.env['_load_page']('TOKEN')
        self.assertIsNone(bundle); self.assertEqual(error,503)

    def test_valid_policy_still_renders(self):
        _,bundle,error=self.env['_load_page']('TOKEN')
        self.assertEqual(bundle,self.bundle); self.assertIsNone(error)


class TemplateReuseTests(unittest.TestCase):
    def test_wall_and_detail_keep_compiled_templates(self):
        from contextlib import nullcontext
        calls=[]
        app=SimpleNamespace(app_context=nullcontext,
                            jinja_env=SimpleNamespace(from_string=lambda value:calls.append(value) or object()))
        env=dict(_LOCK=threading.RLock(),_COMPILED={},_fingerprint=lambda:'v1',_source=lambda name:name)
        load('order_share_native_order_ui.py',['_template'],env)
        wall=env['_template'](app,'guest_customer.html')
        detail=env['_template'](app,'guest_order.html')
        self.assertIs(env['_template'](app,'guest_customer.html'),wall)
        self.assertIs(env['_template'](app,'guest_order.html'),detail)
        self.assertEqual(len(calls),2)
        env['_fingerprint']=lambda:'v2'
        self.assertIsNot(env['_template'](app,'guest_customer.html'),wall)
        self.assertEqual(len(env['_COMPILED']),1)


class PreviewReuseTests(unittest.TestCase):
    def setUp(self):
        self.args={}
        self.calls=[]
        self.path='/share/token/thumb/asset'
        self.asset=dict(asset_key='a'*64,storage_backend='b2_1',
                        object_key='web/a',customer_key='A')
        def sign(asset,seconds=600):
            self.calls.append(('full',seconds))
            return 'signed-'+str(len(self.calls)), 'b2_2' if self.args else 'b2_1'
        def thumb(asset,seconds=600):
            self.calls.append(('thumb',seconds))
            return 'thumb-'+str(len(self.calls)), 'b2_2' if self.args else 'b2_1'
        self.env=dict(time=time,PRIMARY='b2_1',has_request_context=lambda:True,
                      request=SimpleNamespace(path=self.path,args=self.args),
                      _direct=SimpleNamespace(_LOCK=threading.RLock(),_URL_CACHE={}),
                      _thumb=SimpleNamespace(_ORIGINAL_SIGNED_GET=sign,signed_thumb_get=thumb),
                      _PREVIOUS_ROUTER=sign,
                      _PREVIOUS_DIRECT_THUMB=lambda asset:('preview','b2_1',True,0))
        load('order_share_thumb_legacy_fallback.py',
             ['_is_thumb_request','_has_thumb','_requested_b2_failover',
              '_signed_get_compat','_cached_direct_compat'],self.env)

    def test_same_authorized_preview_reuses_signature(self):
        sign=self.env['_signed_get_compat']
        self.assertEqual(sign(self.asset),sign(self.asset))
        self.assertEqual(self.calls,[('full',600)])
        self.assertEqual(sign(dict(self.asset,thumb_object_key='order-cloud/thumbs/a')),
                         ('preview','b2_1'))

    def test_explicit_failover_bypasses_signed_url_cache(self):
        sign=self.env['_signed_get_compat']
        old=sign(self.asset)
        self.args['b2_failover']='1'
        self.assertNotEqual(sign(self.asset),old)
        self.assertEqual(self.env['_cached_direct_compat'](self.asset)[1],'b2_2')
        self.assertEqual(self.env['_cached_direct_compat'](
            dict(self.asset,thumb_object_key='order-cloud/thumbs/a'))[1],'b2_2')
        self.assertEqual(self.calls[-1],('thumb',600))

    def test_full_route_is_not_thumbnail_cache(self):
        self.env['request'].path='/share/token/image/asset'
        sign=self.env['_signed_get_compat']
        self.assertNotEqual(sign(self.asset),sign(self.asset))
        self.assertEqual(len(self.env['_direct']._URL_CACHE),0)


class ArchitectureTests(unittest.TestCase):
    def test_no_zero_bundle_or_background_html_recheck(self):
        first=(ROOT/'order_share_first_paint_patch.py').read_text(encoding='utf-8')
        render=(ROOT/'order_share_render_cache.py').read_text(encoding='utf-8')
        self.assertNotIn('_html_only_load_page_data',first)
        self.assertNotIn('_queue_persisted_recheck',render)
        self.assertIn('_gzip_order_share_html',first)

    def test_short_non_sliding_leases(self):
        tree=ast.parse((ROOT/'order_customer_share_hot_cache.py').read_text(encoding='utf-8'))
        values={target.id:n.value.value for n in tree.body if isinstance(n,ast.Assign)
                and isinstance(n.value,ast.Constant) for target in n.targets if isinstance(target,ast.Name)}
        self.assertEqual(values['_HASH_TTL'],10.0)
        self.assertEqual(values['_SPACE_TTL'],10.0)
        self.assertNotIn('_hot_load_page_data',(ROOT/'order_customer_share_hot_cache.py').read_text())
        self.assertFalse((ROOT/'order_share_request_copy_fast.py').exists())


if __name__=='__main__':
    unittest.main()
