"""SQLite round trips for the tool-run audit trail."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _helpers import seed_case
from daemon.store import StateStore


class ToolChainTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = StateStore(Path(directory.name) / "state.sqlite3")
        self.addCleanup(self.store.close)
        seed_case(self.store, "case-a")

    def test_canonical_hash_uses_persisted_values(self):
        self.store.record_tool_run({
            "case_id": "case-a",
            "agent_id": "   reviewer   ",
            "tool_name": "verify\n  build",
            "command_template": "X" * 512,
            "actual_argv": "工具\t " + "a" * 2200,
            "working_directory": "   /tmp/example  ",
            "policy_version": None,
            "input_sha256": "i" * 65,
            "output_sha256": None,
            "exit_code": "0",
        })
        row = dict(self.store.connection.execute("SELECT * FROM tool_runs").fetchone())
        self.assertEqual(row["tool_name"], "verify build")
        self.assertEqual(row["command_template"], "X" * 500)
        self.assertEqual(row["actual_argv"], "工具 " + "a" * 1997)
        self.assertEqual(row["exit_code"], 0)
        self.assertIsNone(row["approval_id"])
        self.assertIsNone(row["result_ref"])

        # Preserve the original wire format, including how nullable columns
        # are represented when hashing records written by older versions.
        stored_hash = row.pop("chain_hash")
        row.update(approval_id="", result_ref="")
        canonical = json.dumps(row, sort_keys=True, ensure_ascii=False)
        expected = hashlib.sha256(f"case-a|{canonical}".encode()).hexdigest()
        self.assertEqual(stored_hash, expected)
        self.assertTrue(self.store.verify_tool_chain("case-a")["ok"])

        # Verification must compare raw stored values, not re-clean the row.
        self.store.connection.execute("UPDATE tool_runs SET tool_name = 'verify   build'")
        self.assertFalse(self.store.verify_tool_chain("case-a")["ok"])

    def test_two_connections_append_to_one_chain(self):
        other = StateStore(self.store.path)
        self.addCleanup(other.close)

        def append(store):
            for _ in range(10):
                store.record_tool_run({"case_id": "case-a"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(append, [self.store, other]))
        result = self.store.verify_tool_chain("case-a")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["checked"], 20)

    def test_failed_anchor_update_rolls_back_the_append(self):
        self.store.connection.execute(
            "CREATE TRIGGER fail_anchor BEFORE UPDATE OF chain_anchor ON cases "
            "BEGIN SELECT RAISE(ABORT, 'write failed'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "write failed"):
            self.store.record_tool_run({"case_id": "case-a"})
        self.assertEqual(self.store.verify_tool_chain("case-a")["checked"], 0)

    def test_empty_chain_distinguishes_new_case_from_missing_history(self):
        self.assertTrue(self.store.verify_tool_chain("case-a")["ok"])
        self.store.record_tool_run({"case_id": "case-a"})
        self.store.connection.execute("DELETE FROM tool_runs WHERE case_id = 'case-a'")
        self.store.connection.commit()
        result = self.store.verify_tool_chain("case-a")
        self.assertEqual(result["checked"], 0)
        self.assertFalse(result["ok"])
        with self.assertRaisesRegex(ValueError, "anchor"):
            self.store.record_tool_run({"case_id": "case-a"})
        self.assertFalse(self.store.verify_tool_chain("case-a")["ok"])

    def test_deleted_tail_cannot_be_replaced_by_next_append(self):
        self.store.record_tool_run({"case_id": "case-a"})
        self.store.record_tool_run({"case_id": "case-a"})
        self.store.connection.execute("DELETE FROM tool_runs WHERE chain_sequence = 2")
        self.store.connection.commit()
        self.assertFalse(self.store.verify_tool_chain("case-a")["ok"])
        with self.assertRaisesRegex(ValueError, "anchor"):
            self.store.record_tool_run({"case_id": "case-a"})
        self.assertFalse(self.store.verify_tool_chain("case-a")["ok"])
