# ORDER B2 directory migration foundation — NOT active

Target: Render 0004 / flask / main, base bd608e7b02adfdd4334aae821b92adb4edd9472b. No production routes are changed by this branch. The encrypted registry is a bootstrap foundation, not a live authorization source.

Implemented: exact-target read-only catalog comparison including revoked shares; preserve both existing signer keys, choose the current preferred key once; compare ORDER_SHARES bot configurations; encrypt the full minimal registry using a domain-separated derivation of the existing Automation Hub master key. No new credentials. Private bucket check, one-time write only in exclusive maintenance, readback, bounded read and 403 distinct from missing. Summary prints counts and target names only.

Before activation: run collect_registry in the actual Render environment with both TiDBs reachable. Resolve disagreements without overwriting revocation or expiry. Initialize once only during exclusive maintenance. No concurrent B2 uploads are assumed safe. Add serialized, restart-recoverable mutation protocol for creation/revocation/settings/expiry and bot disable/token rotation, and integrate signing, directory, webhook schema guard, Mini App and CN lookup. Preserve staff-group and public share authorization. No stale snapshot can authorize share access. Test switch TIDB1->TIDB2->TIDB1, old signatures from both keys, both DBs down, concurrent writes, B2 unavailable, revocation and disabled bot. Never deploy this foundation alone as if the full feature were complete. No B2 audit/ledger, HOME, COMPANY or other service changes.

## Read-only production preflight

The admin-only GET `/admin/order-shares/api/directory-preflight` reports counts, key presence/equality, bot presence/enabled counts and B2 private/read status. No URL, name or secret values; no writes. Deployment of this diagnostic does not activate the independent directory. An admin may invoke it once with their existing session.
