"""Use only on an isolated, stopped application and an initialized EMPTY target.

Do not import services.__init__ (which registers and starts public runtime hooks).
Never restore an old bundle when subsequent policy changes cannot be accounted for.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("recovery_bundle", ROOT / "services/order_share_recovery_bundle.py")
bundle_api = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle_api)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("bundle", type=Path)
    p.add_argument("--verify", action="store_true")
    p.add_argument("--target")
    p.add_argument("--confirm-sha256")
    p.add_argument("--offline-confirmed", action="store_true",
                   help="operator attests that all share changes since capture have been accounted for and public traffic is stopped")
    args = p.parse_args()
    try:
        if args.bundle.stat().st_size > 12 * 1024 * 1024:
            raise ValueError("oversized backup")
        envelope = json.loads(args.bundle.read_text(encoding="utf8"))
        key, namespace = bundle_api._settings()
        state = bundle_api.unseal(envelope, key, namespace)
        if args.verify:
            print("Authenticated encrypted backup:", state["source_target"], state["captured_at"],
                  "share rows:", len(state["tables"]["cloud_share_tokens"]),
                  "sha256:", envelope["sha256"])
            return 0
        if not args.offline_confirmed or not args.target or args.confirm_sha256 != envelope["sha256"]:
            raise ValueError("explicit target, bundle hash and offline attestation required")
        from tidb_targets import selected_target, failover_enabled, mirror_enabled
        if selected_target() != args.target or failover_enabled() or mirror_enabled():
            raise ValueError("explicit pinned single-target mode required")
        from database import get_db_connection_for_target, get_cursor, get_row_dict
        conn = get_db_connection_for_target(args.target, pooled=False)
        try:
            result = bundle_api.restore_empty(conn, get_cursor, get_row_dict, envelope, key, namespace,
                       expected_target=args.target, confirmed_sha256=args.confirm_sha256,
                       offline_confirmed=True)
        finally:
            conn.close()
        print("Share identity/policy rows restored:", result["restored_share_rows"], "target:", result["target"])
        print("This is NOT evidence of ORDER/assets, B2 visibility or public page parity. Keep public traffic stopped.")
        return 0
    except Exception as exc:
        print("Recovery NOT confirmed:", type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
