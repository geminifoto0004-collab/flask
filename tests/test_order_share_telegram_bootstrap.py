import os
import sqlite3
import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, patch

import importlib.util
from pathlib import Path

# Load the isolated module without importing unrelated services/Pillow.
spec = importlib.util.spec_from_file_location(
    "telegram_bootstrap_under_test",
    Path(__file__).resolve().parents[1] / "services" / "order_share_telegram_bootstrap.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
bootstrap, _COLUMNS = module.bootstrap, module._COLUMNS


class Connection(sqlite3.Connection):
    pass


def db(target):
    conn = sqlite3.connect(":memory:", factory=Connection)
    conn.active_target = target
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE automation_telegram_bots (" +
                 ", ".join(k + (" TEXT PRIMARY KEY" if k == "bot_key" else " TEXT") for k in _COLUMNS) + ")")
    return conn


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.dest = db("TIDB1")
        self.source = db("TIDB2")
        self.addCleanup(self.dest.close)
        self.addCleanup(self.source.close)
        self.source_values = ("orders", "Order links", "ORDER_SHARES", "xingwangorderlinkbot",
                              "encrypted", "1234", "secret", "1", "1", "2026-01-01", "2026-01-02")
        self.env = patch.dict(os.environ, {"ORDER_SHARE_BOT_BOOTSTRAP_SOURCE": "TIDB2",
                                           "ORDER_SHARE_BOT_BOOTSTRAP_TARGET": "TIDB1",
                                           "ORDER_RECOVERY_ISOLATED": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        database = ModuleType("database")
        database.get_cursor = lambda conn: conn.cursor()
        # Keep source DB open so fixtures can inspect it after bootstrap.
        proxy = Mock()
        proxy.cursor.side_effect = self.source.cursor
        database.get_db_connection_for_target = self.connect = Mock(return_value=proxy)
        crypto = ModuleType("blueprints.automation_hub.crypto")
        crypto.decrypt_secret = Mock(return_value="test-only-token")
        self.modules = patch.dict(sys.modules, {"database": database,
                                  "blueprints.automation_hub.crypto": crypto})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def insert(self, conn, values):
        conn.execute("INSERT INTO automation_telegram_bots VALUES (" +
                     ", ".join("?" for _ in _COLUMNS) + ")", values)
        conn.commit()

    def test_copies_registration_once_without_changing_source(self):
        self.insert(self.source, self.source_values)
        self.assertEqual(bootstrap(self.dest), "copied")
        self.assertEqual(tuple(self.dest.execute("SELECT * FROM automation_telegram_bots").fetchone()),
                         self.source_values)
        self.connect.assert_called_once_with("TIDB2", pooled=False)
        self.assertEqual(bootstrap(self.dest), "already_registered")
        self.connect.assert_called_once()
        self.assertEqual(tuple(self.source.execute("SELECT * FROM automation_telegram_bots").fetchone()),
                         self.source_values)

    def test_disabled_target_remains_authoritative(self):
        disabled = list(self.source_values)
        disabled[7] = "0"
        self.insert(self.dest, disabled)
        self.insert(self.source, self.source_values)
        self.assertEqual(bootstrap(self.dest), "already_registered")
        self.connect.assert_not_called()
        self.assertEqual(self.dest.execute("SELECT enabled FROM automation_telegram_bots").fetchone()[0], "0")

    def test_disabled_source_is_not_reenabled(self):
        disabled = list(self.source_values)
        disabled[7] = "0"
        self.insert(self.source, disabled)
        self.assertEqual(bootstrap(self.dest), "copied")
        self.assertEqual(self.dest.execute("SELECT enabled FROM automation_telegram_bots").fetchone()[0], "0")

    def test_isolation_never_opens_old_db(self):
        with patch.dict(os.environ, {"ORDER_RECOVERY_ISOLATED": "1"}):
            self.assertEqual(bootstrap(self.dest), "isolated")
        self.connect.assert_not_called()

    def test_not_requested_or_wrong_target_never_opens_old_db(self):
        with patch.dict(os.environ, {"ORDER_SHARE_BOT_BOOTSTRAP_SOURCE": "",
                                    "ORDER_SHARE_BOT_BOOTSTRAP_TARGET": ""}):
            self.assertEqual(bootstrap(self.dest), "not_requested")
        self.assertEqual(bootstrap(self.source), "not_selected")
        self.connect.assert_not_called()

    def test_unavailable_source_does_not_change_destination(self):
        self.connect.side_effect = RuntimeError("private driver error")
        self.assertEqual(bootstrap(self.dest), "migration_failed")
        self.assertEqual(self.dest.execute("SELECT COUNT(*) FROM automation_telegram_bots").fetchone()[0], 0)

    def test_conflicting_key_not_overwritten(self):
        conflicting = list(self.source_values)
        conflicting[3] = "anotherbot"
        self.insert(self.dest, conflicting)
        self.insert(self.source, self.source_values)
        self.assertEqual(bootstrap(self.dest), "destination_key_exists")
        self.assertEqual(tuple(self.dest.execute("SELECT * FROM automation_telegram_bots").fetchone()),
                         tuple(conflicting))


if __name__ == "__main__":
    unittest.main()
