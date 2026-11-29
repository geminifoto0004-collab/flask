"""Offline test for the authenticated B2 failover repair signer."""
import ast
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]


class B2RepairPresignTests(unittest.TestCase):
    def test_forced_reupload_targets_the_healthy_backend_and_preserves_indexed_key(self):
        source = (ROOT / "services" / "order_cloud_direct_multi_b2.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        node = next(item for item in tree.body
                    if isinstance(item, ast.FunctionDef) and item.name == "_direct_presign_result")
        upload = Mock(return_value="https://b2.invalid/put")
        existing = {
            "object_key": "customers/c1/orders/o1/workflows/_order/images/abc.jpg",
            "storage_backend": "b2_primary",
            "content_type": "image/jpeg",
            "file_size": 1234,
            "asset_key": "asset-1",
        }
        namespace = {
            "PRIMARY": "b2_primary",
            "SECONDARY": "b2_secondary",
            "_ALLOWED_BACKENDS": {"b2_primary", "b2_secondary"},
            "_NEW_IMAGE_MAX_BYTES": 1_000_000,
            "_LEGACY_MAX_BYTES": 15 * 1024 * 1024,
            "backend_ready": lambda backend: backend in {"b2_primary", "b2_secondary"},
            "config_for_backend": Mock(),
            "_validate_sha256": lambda value: value,
            "_validate_content_type": lambda value: value,
            "_existing_asset": lambda *args, **kwargs: existing,
            "_resolve_owner": lambda *args, **kwargs: ("1008632", "customer-1", None),
            "_scoped_object_key": lambda *args, **kwargs: "canonical-new-key.jpg",
            "_presigned_put": upload,
            "asset_service": SimpleNamespace(_asset_key=lambda *args: "asset-1"),
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<presign>", "exec"), namespace)

        result = namespace["_direct_presign_result"]({
            "order_number": "1008632",
            "sha256": "a" * 64,
            "content_type": "image/jpeg",
            "file_size": 1234,
            "force_reupload_backend": "b2_secondary",
            "skip_existing_probe": True,
        })

        self.assertFalse(result["exists"])
        self.assertEqual(result["storage_backend"], "b2_secondary")
        self.assertEqual(result["object_key"], existing["object_key"])
        self.assertEqual(result["upload_mode"], "sync_b2_failover_reupload")
        upload.assert_called_once_with(
            "b2_secondary", existing["object_key"], "image/jpeg", seconds=1800
        )


if __name__ == "__main__":
    unittest.main()
