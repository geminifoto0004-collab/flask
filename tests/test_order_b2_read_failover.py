"""Offline tests for the one-time authenticated share-image B2 retry."""
import ast
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, namespace):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    node = next(item for item in tree.body
                if isinstance(item, ast.FunctionDef) and item.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


class B2ReadFailoverTests(unittest.TestCase):
    def test_full_image_defaults_to_indexed_backend_and_retries_alternate_only_when_flagged(self):
        source = ROOT / "services" / "order_cloud_multi_b2_public.py"
        client = Mock()
        client.generate_presigned_url.return_value = (
            "https://b2.invalid/object?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        )
        cfg = {"bucket_name": "private"}
        ns = {
            "PRIMARY": "b2_primary",
            "SECONDARY": "b2_secondary",
            "_ALLOWED_BACKENDS": {"b2_primary", "b2_secondary"},
            "has_request_context": lambda: True,
            "request": SimpleNamespace(args={}),
            "config_for_backend": Mock(return_value=cfg),
            "_cdn_asset_url": lambda asset: None,
            "_cached_client": lambda backend: (client, cfg),
        }
        sign = load_function(source, "_signed_get", ns)
        asset = {"storage_backend": "b2_primary", "object_key": "customers/c1/image.jpg"}

        url, backend = sign(asset)
        self.assertEqual(backend, "b2_primary")
        self.assertEqual(url, client.generate_presigned_url.return_value)
        client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "private", "Key": "customers/c1/image.jpg"},
            ExpiresIn=600,
        )
        ns["config_for_backend"].assert_not_called()

        ns["request"].args = {"b2_failover": "1"}
        url, backend = sign(asset)
        self.assertEqual(backend, "b2_secondary")
        ns["config_for_backend"].assert_called_once_with("b2_secondary", required=True)
        self.assertEqual(client.generate_presigned_url.call_count, 2)

    def test_thumbnail_uses_the_same_alternate_backend_and_exact_thumb_key(self):
        source = ROOT / "services" / "order_share_thumb_metadata_patch.py"
        client = Mock()
        client.generate_presigned_url.return_value = (
            "https://b2.invalid/thumb?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        )
        cfg = {"bucket_name": "private"}
        media = SimpleNamespace(
            _ALLOWED_BACKENDS={"b2_primary", "b2_secondary"},
            SECONDARY="b2_secondary",
            _cdn_asset_url=lambda asset: None,
            _cached_client=lambda backend: (client, cfg),
        )
        ns = {
            "PRIMARY": "b2_primary",
            "_media": media,
            "has_request_context": lambda: True,
            "request": SimpleNamespace(args={"b2_failover": "1"}),
            "config_for_backend": Mock(return_value=cfg),
        }
        sign = load_function(source, "signed_thumb_get", ns)
        url, backend = sign({
            "storage_backend": "b2_primary",
            "thumb_object_key": "order-cloud/thumbs/abc.jpg",
        })
        self.assertEqual(backend, "b2_secondary")
        self.assertEqual(url, client.generate_presigned_url.return_value)
        client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "private", "Key": "order-cloud/thumbs/abc.jpg"},
            ExpiresIn=600,
        )
        ns["config_for_backend"].assert_called_once_with("b2_secondary", required=True)

    def test_browser_retry_is_limited_to_share_media_and_once(self):
        template = ROOT / "order_tracking" / "templates" / "tracking" / "_guest_share_runtime_patch.html"
        text = template.read_text(encoding="utf-8")
        self.assertIn("document.addEventListener('error'", text)
        self.assertIn("img.dataset.orderB2FailoverTried==='1'", text)
        self.assertIn("url.searchParams.set('b2_failover','1')", text)
        self.assertIn("(?:image|asset|thumb)", text)
        self.assertIn("/^\\/share\\/", text)


if __name__ == "__main__":
    unittest.main()
