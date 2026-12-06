# ORDER CDN v2 — staged rollout

The selected TiDB remains the authority for current orders and share policy.
Render signs a GET against the selected, authorized B2 backend. Cloudflare's
new /order-v2 route verifies a separate short-lived capability and caches
verified image bytes by customer scope, rendition, SHA256. It does not use
TiDB or B2 slot numbers as cache identity. Existing slot configuration remains
the authority; no new database or storage bucket is created.

Render configuration (off by default):
- ORDER_CDN_V2_ENABLED=1
- ORDER_CDN_BASE_URL = existing Cloudflare Worker HTTPS origin
- ORDER_CDN_GRANT_KEY = independent random secret, same as Cloudflare Worker

Deploy Worker first; configure matching secrets independently on both services.
Enable Render v2 only after the Worker is ready. Verify both TiDB1 and TiDB2
with B2 primary and secondary, including actual selected-target and bucket
probes, a cold Worker image miss, a hot HIT, and permission/expiry cases.
Once all consumers are migrated, enable ORDER_CDN_REQUIRE_GRANT=1 on Worker.
Until then legacy raw CDN routes are retained for compatibility. Revert strict
mode before turning off Render v2.

Browser wall previews are cached by share identity and byte digest in Cache
Storage. Each page must be freshly authorized, refresh reconciles the allowlist,
and the page masks old data after a 90-second verification lease expires.
A 404/403/410 invalidates the cache and reloads. No offline HTML is cached;
only verified v2 bytes may be persisted. Browser quota/eviction is best effort.
Original/detail images are not proactively stored in managed browser cache.
Existing signed URL lease remains at most 600 seconds; no guarantee of instant
remote erasure of already delivered image bytes or copied bearer URLs.

Rollback: disable strict Worker mode before switching off Render v2. Existing
links, QR codes, local ORDER sync, B2 keys and TiDB schema are unchanged.
No production activation or real four-combination verification is implied by CI.
