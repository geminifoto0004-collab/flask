"""V382 version inventory tests; no network."""
import os
import unittest
from unittest.mock import Mock, patch
from cryptography.fernet import Fernet
from services.order_b2_capacity_v382 import sweep_page

B = "b2_primary"
CFG = dict(bucket_name="test", endpoint="https://example.invalid", key_id="test")
def page(size, *, more=False, marker="next", latest=True):
    return {"IsTruncated": more, "Versions": [{"Size":size,"IsLatest":latest}],
            "DeleteMarkers": [{"Key":"test"}], "NextKeyMarker":marker,
            "NextVersionIdMarker":"ver"}
class Inventory(unittest.TestCase):
    def setUp(self):
        self.client=Mock()
        self.codec=Fernet(Fernet.generate_key())
    def run_(self, cursor="", cfg=CFG):
        return sweep_page(self.client,cfg,B,cursor,codec=self.codec)
    def test_versions_including_old(self):
        self.client.list_object_versions.side_effect=[page(50,more=True),page(40,latest=False)]
        with patch.dict(os.environ,{"ORDER_B2_CAPACITY_BYTES_B2_PRIMARY":"100"}):
            result=self.run_()
        self.assertTrue(result["complete"])
        self.assertEqual(result["observed_bytes"],90)
        self.assertEqual(result["noncurrent_bytes"],40)
        self.assertEqual(result["alert"],"critical")
        self.assertEqual(self.client.list_object_versions.call_count,2)
    def test_resume_is_bounded_and_configuration_bound(self):
        self.client.list_object_versions.side_effect=[page(10,more=True,marker="a"),page(20,more=True,marker="b"),page(30)]
        first=self.run_()
        self.assertFalse(first["complete"])
        self.assertIsNone(first["percent"])
        self.assertEqual(self.client.list_object_versions.call_count,2)
        with self.assertRaises(ValueError): self.run_(first["cursor"],dict(CFG,bucket_name="other"))
        final=self.run_(first["cursor"])
        self.assertEqual(final["observed_bytes"],60)
        self.assertTrue(final["complete"])
        self.assertEqual(self.client.list_object_versions.call_args.kwargs["KeyMarker"],"b")
    def test_error_not_empty_success(self):
        self.client.list_object_versions.side_effect=RuntimeError("403")
        with self.assertRaises(RuntimeError):self.run_()
    def test_nonadvancing_cursor(self):
        self.client.list_object_versions.return_value=page(10,more=True)
        with self.assertRaises(ValueError): self.run_()
    def test_invalid_cursor(self):
        with self.assertRaises(ValueError):self.run_("bad")
        self.client.list_object_versions.assert_not_called()
    def test_missing_budget_unknown(self):
        self.client.list_object_versions.return_value=page(80)
        with patch.dict(os.environ,{"ORDER_B2_CAPACITY_BYTES_B2_PRIMARY":""}):
            row=self.run_()
        self.assertIsNone(row["percent"])
        self.assertEqual(row["alert"],"unconfirmed")
if __name__=="__main__":unittest.main()
