"""Offline indexed-location and cross-batch cooldown regression."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import threading
import types
import unittest
from unittest.mock import Mock

SOURCE = Path(__file__).resolve().parents[1] / "services/order_cloud_asset_service.py"
P, S = "b2_primary", "b2_secondary"
SHA = "a" * 64
T = "image/jpeg"
KEY = "customers/c_example/assets/" + SHA + ".jpg"
LEGACY = "order-cloud/images/aa/" + SHA + ".jpg"

def load(names, scope):
    tree = ast.parse(SOURCE.read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), scope)
    return scope

class IndexedAudit(unittest.TestCase):
    def setup_batch(self, locations, outcomes, unavailable=()):
        calls = []
        now = [100.0]
        def head(backend, key, client_cfg=None):
            calls.append((backend,key))
            value = outcomes.get((backend,key))
            if isinstance(value, Exception):
                raise value
            return value
        scope = load(["check_image_hash_batch","_audit_cap_blocked","_audit_mark_cap"], {
            "BACKENDS": (P,S), "threading": threading, "ThreadPoolExecutor": ThreadPoolExecutor,
            "activity_context": lambda _: nullcontext(), "_validate_sha256": lambda x:x,
            "_validate_content_type":lambda x:x, "_object_key":lambda *_:LEGACY,
            "_audit_indexed_locations":lambda hashes: {(SHA,T):set(locations)},
            "backend_health":lambda force: {"primary":{"status":"error" if P in unavailable else "ok"},
                                          "secondary":{"status":"error" if S in unavailable else "ok"}},
            "_backend_client":lambda b:object(), "_head_backend_object":head,
            "_is_class_b_cap_exceeded":lambda e:str(e)=="cap",
            "_AUDIT_CAP_LOCK":threading.Lock(),"_AUDIT_CAP_UNTIL":{},
            "_AUDIT_CAP_COOLDOWN_SECONDS":3600,"time":types.SimpleNamespace(monotonic=lambda:now[0]),
        })
        def run():
            return scope["check_image_hash_batch"]([{"client_id":"one","sha256":SHA,"content_type":T}],max_workers=1)["items"][0]
        return run,calls,now

    def test_indexed_secondary_exact_path_only_one_head(self):
        run,calls,_ = self.setup_batch({(S,KEY)},{(S,KEY):{"ContentLength":100}})
        self.assertTrue(run()["result"]["exists"])
        self.assertEqual(calls,[(S,KEY)])

    def test_indexed_primary_no_secondary(self):
        run,calls,_ = self.setup_batch({(P,KEY)},{(P,KEY):{"ContentLength":100}})
        self.assertTrue(run()["result"]["exists"])
        self.assertEqual(calls,[(P,KEY)])

    def test_cap_stops_later_batches_without_claiming_missing(self):
        run,calls,now = self.setup_batch({(S,KEY)},{(S,KEY):RuntimeError("cap")})
        self.assertFalse(run()["ok"])
        self.assertFalse(run()["ok"])
        self.assertEqual(calls,[(S,KEY)])
        now[0] += 3601
        self.assertFalse(run()["ok"])
        self.assertEqual(calls,[(S,KEY),(S,KEY)])

    def test_plain_403_is_unknown_and_no_alternate_scan(self):
        run,calls,_ = self.setup_batch({(S,KEY)},{(S,KEY):RuntimeError("403")})
        self.assertFalse(run()["ok"])
        self.assertEqual(calls,[(S,KEY)])

    def test_legacy_fallback_when_no_index(self):
        run,calls,_ = self.setup_batch(set(),{(S,LEGACY):{"ContentLength":20}})
        self.assertTrue(run()["result"]["exists"])
        self.assertEqual(calls,[(P,LEGACY),(S,LEGACY)])

    def test_missing_pointer_with_alternate_copy_is_not_success(self):
        run,calls,_ = self.setup_batch({(S,KEY)},{(P,KEY):{"ContentLength":20}})
        self.assertFalse(run()["ok"])
        self.assertIn("index repair",run()["error"])

    def test_both_missing_is_absent(self):
        run,calls,_ = self.setup_batch({(S,KEY)}, {})
        self.assertFalse(run()["result"]["exists"])
        self.assertEqual(len(calls),4)

    def test_unavailable_index_is_unknown(self):
        run,calls,_ = self.setup_batch({(S,KEY)}, {}, unavailable=(S,))
        self.assertFalse(run()["ok"])
        self.assertEqual(calls,[])

    def test_index_read_failure_never_probes(self):
        health=Mock()
        scope=load(["check_image_hash_batch"],{
            "_validate_sha256":lambda x:x,"_validate_content_type":lambda x:x,
            "_object_key":lambda *_:LEGACY,
            "_audit_indexed_locations":Mock(side_effect=RuntimeError("db unavailable")),
            "backend_health":health,
        })
        with self.assertRaisesRegex(RuntimeError,"db unavailable"):
            scope["check_image_hash_batch"]([{"client_id":"one","sha256":SHA,"content_type":T}])
        health.assert_not_called()
