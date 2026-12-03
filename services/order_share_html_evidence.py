"""Conditional public HTML audit evidence, after all existing page transformations.

No additional authorization, data loading, persistent cache, or background work.
Only a successfully rendered wall can issue proof. A fresh challenge prevents
replaying an intermediary's old validation response as a new origin response.
"""
import hashlib
import re


def apply_html_audit_evidence(request, response):
    parts = str(request.path or "").strip("/").split("/")
    nonce = request.headers.get("X-Order-Audit-Nonce", "")
    if (request.method != "GET" or len(parts) != 2 or parts[0] != "share"
            or not parts[1] or request.headers.get("X-Order-Audit-Version") != "1"
            or not re.fullmatch(r"[0-9a-f]{32}", nonce)
            or response.status_code != 200 or response.direct_passthrough
            or response.is_streamed or response.mimetype != "text/html"
            or response.headers.get("Content-Encoding")):
        return response
    # This is the emitted representation, not a revision inferred from the
    # underlying database, snapshot timestamp, or HTML cache lookup.
    payload = response.get_data()
    digest = hashlib.sha256(payload).hexdigest()
    response.set_etag(digest)
    response.headers["X-Order-Audit-Version"] = "1"
    response.headers["X-Order-Audit-Nonce"] = nonce
    response.headers["X-Order-Audit-HTML-SHA256"] = digest
    response.headers["Cache-Control"] = "private, no-store, max-age=0, must-revalidate"
    if request.headers.get("If-None-Match") == '"' + digest + '"':
        response.set_data(b"")
        response.status_code = 304
    return response
