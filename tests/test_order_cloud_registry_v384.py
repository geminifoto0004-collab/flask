"""Offline V384 registry contract tests without importing application services."""
import ast
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]
def load_function(path, name):
    tree=ast.parse((ROOT/path).read_text())
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    ns={}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),ns)
    return ns[name]

class RegistryContract(unittest.TestCase):
    def test_missing_parent_unknown(self):
        f=load_function("services/order_cloud_registry_v384.py","visibility_state")
        self.assertEqual(f({"asset_active":0,"order_present":None}),"UNKNOWN")
    def test_hidden_flag(self):
        f=load_function("services/order_cloud_registry_v384.py","visibility_state")
        self.assertEqual(f({"asset_active":1,"order_present":"1","customer_visible":0,"order_active":1}),"HIDDEN_REFERENCE")
    def test_visible_is_protected(self):
        f=load_function("services/order_cloud_registry_v384.py","visibility_state")
        self.assertEqual(f({"asset_active":1,"order_present":"1","customer_visible":1,"order_active":1}),"PROTECT")
    def test_no_delete_authority(self):
        p=ROOT/"services/order_cloud_registry_v384.py"
        source=p.read_text()
        self.assertNotIn("delete_object(",source)
        self.assertNotIn("put_object(",source)
        self.assertNotIn("deletion_authorized\":True",source)
    def test_ordinary_probe_cannot_be_skipped(self):
        source=(ROOT/"services/order_cloud_direct_multi_b2.py").read_text()
        self.assertIn("skip_existing_probe = False",source)
        self.assertIn("B2 object existence unknown; upload deferred",source)
        ast.parse(source)

if __name__=="__main__":unittest.main()
