"""Test exact emitted response evidence without accessing customer data."""
import hashlib
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

path = Path(__file__).resolve().parents[1] / "services/order_share_html_evidence.py"
spec = importlib.util.spec_from_file_location("html_evidence", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

NONCE = "a" * 32
BODY = b'<html data-guest-status-filter="all">sample</html>'
DIGEST = hashlib.sha256(BODY).hexdigest()


class Response:
    status_code = 200
    mimetype = "text/html"
    direct_passthrough = False
    is_streamed = False

    def __init__(self, body=BODY, **kw):
        self.body = body
        self.headers = {}
        self.__dict__.update(kw)

    def get_data(self): return self.body
    def set_data(self, value): self.body = value
    def set_etag(self, value): self.headers["ETag"] = '"' + value + '"'


def request(**kw):
    headers = {"X-Order-Audit-Version":"1","X-Order-Audit-Nonce":NONCE}
    headers.update(kw.pop("headers",{}))
    return SimpleNamespace(**dict({"method":"GET","path":"/share/test-token","headers":headers},**kw))


class HtmlEvidenceTests(unittest.TestCase):
    def test_200_proof_preserves_body(self):
        response=module.apply_html_audit_evidence(request(),Response())
        self.assertEqual(response.body,BODY)
        self.assertEqual(response.headers["X-Order-Audit-HTML-SHA256"],DIGEST)
        self.assertEqual(response.headers["X-Order-Audit-Nonce"],NONCE)
        self.assertIn("no-store",response.headers["Cache-Control"])
        self.assertEqual(response.status_code,200)

    def test_exact_content_304(self):
        response=module.apply_html_audit_evidence(request(headers={"If-None-Match":'"'+DIGEST+'"'}),Response())
        self.assertEqual(response.status_code,304)
        self.assertEqual(response.body,b"")
        self.assertEqual(response.headers["ETag"],'"'+DIGEST+'"')

    def test_changed_body_200(self):
        response=module.apply_html_audit_evidence(request(headers={"If-None-Match":'"'+DIGEST+'"'}),Response(BODY+b"!"))
        self.assertEqual(response.status_code,200)
        self.assertNotEqual(response.headers["X-Order-Audit-HTML-SHA256"],DIGEST)

    def test_no_proof_for_errors_or_other_routes(self):
        for req,res in [(request(),Response(status_code=410)),(request(),Response(status_code=503)),
                        (request(path="/share/test-token/order/1"),Response()),
                        (request(method="HEAD"),Response()),
                        (request(headers={"X-Order-Audit-Nonce":"bad"}),Response()),
                        (request(headers={"X-Order-Audit-Version":""}),Response()),
                        (request(),Response(mimetype="application/json")),
                        (request(),Response(is_streamed=True)),
                        (request(),Response(headers={"Content-Encoding":"gzip"}))]:
            self.assertNotIn("X-Order-Audit-HTML-SHA256",module.apply_html_audit_evidence(req,res).headers)

    def test_weak_or_wildcard_etag_never_reused(self):
        for value in ("*", 'W/"'+DIGEST+'"'):
            self.assertEqual(module.apply_html_audit_evidence(request(headers={"If-None-Match":value}),Response()).status_code,200)

    def test_new_request_nonce_echoed(self):
        nonce="b"*32
        response=module.apply_html_audit_evidence(request(headers={"X-Order-Audit-Nonce":nonce,"If-None-Match":'"'+DIGEST+'"'}),Response())
        self.assertEqual(response.headers["X-Order-Audit-Nonce"],nonce)


if __name__=="__main__": unittest.main()
