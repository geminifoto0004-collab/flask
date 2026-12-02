"""Offline checks for V281 metadata-only visibility, no TiDB/B2 credentials."""
import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVICE = (ROOT / "services/order_cloud_asset_service.py").read_text(encoding="utf-8")
BLUEPRINT = (ROOT / "blueprints/b2_test_bp.py").read_text(encoding="utf-8")
PAGE = (ROOT / "services/order_public_share_multi_b2_page.py").read_text(encoding="utf-8")
PUBLIC = (ROOT / "services/order_public_share_fast.py").read_text(encoding="utf-8")
MEDIA = (ROOT / "services/order_cloud_multi_b2_public.py").read_text(encoding="utf-8")
POLICY = (ROOT / "services/order_share_image_policy.py").read_text(encoding="utf-8")
SNAPSHOT = (ROOT / "services/order_customer_share_snapshot.py").read_text(encoding="utf-8")


class FakeCursor:
    def __init__(self, share_exists=True, found_keys=None):
        self.share_exists = share_exists
        self.found_keys = found_keys
        self.statements = []
        self.current = None
        self.params = ()
    def execute(self, sql, params=()):
        self.current = str(sql)
        self.params = tuple(params)
        self.statements.append((self.current, self.params))
    def fetchone(self):
        if "FROM cloud_share_tokens" in (self.current or ""):
            return {"token_hash": "valid"} if self.share_exists else None
        return None
    def fetchall(self):
        if "SELECT asset_key FROM cloud_assets" not in (self.current or ""):
            return []
        requested = self.params[1:]
        return [{"asset_key": k} for k in requested
                if self.found_keys is None or k in self.found_keys]


class FakeConnection:
    def __init__(self, target="TIDB1", share_exists=True, found_keys=None):
        self.active_target = target
        self.cursor = FakeCursor(share_exists, found_keys)
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
    def commit(self):
        self.commits += 1
    def rollback(self):
        self.rollbacks += 1
    def close(self):
        self.closed += 1


def visible_function(conn):
    tree = ast.parse(SERVICE)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                and n.name == "set_asset_visibility_batch")
    scope = {
        "re": re,
        "get_db_connection": lambda: conn,
        "get_cursor": lambda c: c.cursor,
        "get_row_dict": lambda row, cur: dict(row),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "asset_service.py", "exec"), scope)
    return scope[node.name]


class V281VisibilityTests(unittest.TestCase):
    KEY_A = "a" * 64
    KEY_B = "b" * 64

    def test_flag_only_update_no_b2_and_no_delete(self):
        conn = FakeConnection()
        run = visible_function(conn)
        out = run("CLIENT A", [
            {"asset_key": self.KEY_A, "customer_visible": False},
            {"asset_key": self.KEY_B, "customer_visible": True},
        ], "TIDB1")
        self.assertEqual(out["updated"], 2)
        self.assertFalse(out["b2_touched"])
        self.assertEqual(out["deleted"], 0)
        self.assertEqual(conn.commits, 1)
        updates = [(q, args) for q, args in conn.cursor.statements
                   if q.startswith("UPDATE cloud_assets")]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0][1], (False, "CLIENT A", self.KEY_A))
        self.assertEqual(updates[1][1], (True, "CLIENT A", self.KEY_B))
        self.assertTrue(all("object_key" not in q and "DELETE" not in q for q, _ in conn.cursor.statements))

    def test_no_active_web_share_does_not_write(self):
        conn = FakeConnection(share_exists=False)
        with self.assertRaisesRegex(ValueError, "no active WEB share"):
            visible_function(conn)("CLIENT A", [{"asset_key": self.KEY_A, "customer_visible": False}], "TIDB1")
        self.assertEqual(conn.commits, 0)
        self.assertFalse(any(q.startswith("UPDATE") for q, _ in conn.cursor.statements))

    def test_wrong_target_fails_before_db_queries(self):
        conn = FakeConnection(target="TIDB2")
        with self.assertRaisesRegex(ValueError, "target changed"):
            visible_function(conn)("CLIENT A", [{"asset_key": self.KEY_A, "customer_visible": False}], "TIDB1")
        self.assertEqual(conn.cursor.statements, [])
        self.assertEqual(conn.commits, 0)

    def test_foreign_customer_assets_cannot_be_changed(self):
        conn = FakeConnection(found_keys=set())
        with self.assertRaisesRegex(ValueError, "foreign customer assets"):
            visible_function(conn)("CLIENT A", [{"asset_key": self.KEY_A, "customer_visible": False}], "TIDB1")
        self.assertFalse(any(q.startswith("UPDATE") for q, _ in conn.cursor.statements))
        self.assertEqual(conn.commits, 0)

    def test_duplicate_and_invalid_keys_rejected(self):
        conn = FakeConnection()
        run = visible_function(conn)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            run("CLIENT A", [
                {"asset_key": self.KEY_A, "customer_visible": False},
                {"asset_key": self.KEY_A, "customer_visible": True}
            ], "TIDB1")
        with self.assertRaisesRegex(ValueError, "invalid asset_key"):
            run("CLIENT A", [{"asset_key": "BAD", "customer_visible": True}], "TIDB1")
        self.assertEqual(conn.cursor.statements, [])

    def test_protected_endpoint_and_cache_refresh(self):
        route = BLUEPRINT.split('def order_cloud_asset_visibility_batch():', 1)[1].split(
            '@b2_test_bp.route(', 1)[0]
        self.assertIn('authorized("replicas:verify-repair")', route)
        self.assertIn('X-Order-Checkpoint-Key', route)
        self.assertIn('hmac.compare_digest', route)
        self.assertIn('queue_snapshot_refresh(', route)
        self.assertIn('invalidate_customer_html_cache(', route)
        self.assertIn('invalidate_asset_cache(', route)

    def test_public_paths_respect_per_asset_visibility(self):
        self.assertIn('FROM cloud_assets WHERE asset_key=? AND active=TRUE AND customer_visible=TRUE', SERVICE)
        self.assertIn('a.active=TRUE AND a.customer_visible=TRUE', SNAPSHOT)
        self.assertIn('a.active=TRUE AND a.customer_visible=TRUE', PAGE)
        self.assertIn('filter_assets_in_space(space, share)', PUBLIC)
        self.assertIn("_visible_asset(bundle, share, asset_key)", PUBLIC)
        self.assertIn("_asset_for_share(token, asset_key)", MEDIA)
        self.assertIn("asset.get('customer_visible')", POLICY)

    def test_local_and_render_share_canonical_timeline_digest(self):
        # Same independently pinned test vector in COMPANY V283 and HOME V282.
        import hashlib
        import json
        tree = ast.parse(SERVICE)
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_order_json")
        env = {"json": json}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "order_cloud_asset_service.py", "exec"), env)
        payload = {
            "order_number": "1008621", "customer_name": "CLIENT A",
            "customer_key": "CLIENT A", "order_status": "ACTIVE",
            "workflows": [{
                "workflow_key": "1008621-1", "status": "EN PROCESO",
                "timeline": [
                    {"status": "EN PROCESO", "action_date": "2026-11-06T12:30:00"},
                    {"status": "COMPLETED", "action_date": "2026-11-06T13:15:00"},
                ],
            }],
            "logistics": [],
        }
        encoded = env["_order_json"](payload, sort_keys=True)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        self.assertEqual(digest, "6bf5bdff8927c4a48c529914843008699e8152d586f60e698a309eff52ae8eb4")
        changed = dict(payload)
        changed["workflows"] = [{
            **payload["workflows"][0],
            "timeline": payload["workflows"][0]["timeline"] + [
                {"status": "REOPENED", "action_date": "2026-11-07T08:00:00"}],
        }]
        self.assertNotEqual(
            hashlib.sha256(env["_order_json"](changed, sort_keys=True).encode("utf-8")).hexdigest(),
            digest,
        )

    def test_public_columns_migrate_before_first_customer_request(self):
        public = (ROOT / "services/order_public_share_fast.py").read_text(encoding="utf-8")
        ensure = public.split("def _ensure_share_columns():", 1)[1].split("def _resolve_share(", 1)[0]
        self.assertIn("init_order_cloud_asset_table()", ensure)
        self.assertIn("_ensure_share_columns()", public.split("def _resolve_share(", 1)[1])

    def test_reregister_does_not_unhide_existing_image(self):
        self.assertIn('effective_visible = (bool(existing.get("customer_visible", True))', SERVICE)
        self.assertIn('customer_visible=None):', SERVICE)
        self.assertIn('effective_visible, asset_key', SERVICE)


if __name__ == "__main__":
    unittest.main()
