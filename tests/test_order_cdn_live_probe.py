import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("probe", ROOT/"services/order_cdn_live_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

class ProbeTests(unittest.TestCase):
    def test_parser_accepts_only_authorized_preview_shapes(self):
        p = probe._PreviewParser()
        token = "a"*43
        sha = "b"*64
        route = "/share/"+token+"/thumb/"+sha
        p.feed(f'<img data-order-preview-route="{route}" data-order-preview-sha="{sha}"><img data-order-preview-route="https://evil.example" data-order-preview-sha="{sha}">')
        self.assertEqual(p.rows,[(route,sha)])
    def test_disabled_by_default(self):
        with patch.dict(probe.os.environ,{},clear=True), patch.object(probe.threading,"Thread") as thread:
            probe.schedule(object())
            thread.assert_not_called()

if __name__=="__main__": unittest.main()
