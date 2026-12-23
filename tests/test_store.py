"""Unit tests for the SQLite WAL BoardStore engine."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from agent_board_mcp.store import (
    BoardStore,
    default_db_path,
    normalize_handle,
    normalize_recipient,
    normalize_rel_path,
)


class NormalizationTests(unittest.TestCase):
    def test_handle_and_recipient_normalization(self) -> None:
        self.assertEqual(normalize_handle("@Claude_Code "), "claude_code")
        self.assertEqual(normalize_handle("  Antigravity! "), "antigravity")
        self.assertEqual(normalize_handle("@@@"), "agent")
        self.assertEqual(normalize_recipient("@all"), "all")
        self.assertEqual(normalize_recipient("*"), "all")
        self.assertEqual(normalize_recipient("@claude"), "claude")

    def test_relative_path_normalization_and_traversal_guard(self) -> None:
        self.assertEqual(normalize_rel_path("./core/views.py"), "core/views.py")
        self.assertEqual(normalize_rel_path("core\\sub\\../views.py"), "core/views.py")
        with self.assertRaises(ValueError):
            normalize_rel_path("../outside.py")
        with self.assertRaises(ValueError):
            normalize_rel_path("   ")

    def test_default_db_path_scoping(self) -> None:
        p_room1 = default_db_path(room="my-room")
        p_room2 = default_db_path(room="my-room")
        p_other = default_db_path(room="other-room")
        self.assertEqual(p_room1, p_room2)
        self.assertNotEqual(p_room1, p_other)


class BoardStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.store = BoardStore(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_join_auto_suffix_and_leave(self) -> None:
        s1 = self.store.join("claude", harness="claude-code", role="reviewer", pid=os.getpid())
        s2 = self.store.join("claude", harness="claude-code", role="tests", pid=os.getpid())
        self.assertEqual(s1.handle, "claude")
        self.assertEqual(s2.handle, "claude-2")

        # Updating same instance keeps its handle
        s1_updated = self.store.join("claude", harness="claude-code", role="security", instance_id=s1.instance_id)
        self.assertEqual(s1_updated.handle, "claude")
        self.assertEqual(s1_updated.role, "security")

        self.store.leave(s1.instance_id)
        s3 = self.store.join("claude", harness="claude-code", pid=os.getpid())
        self.assertEqual(s3.handle, "claude")

    def test_stale_dead_pid_reaping_frees_handle_and_file_claims(self) -> None:
        # Agent joins alive, claims a file, then simulates a crashed process (dead PID)
        ghost = self.store.join("claude", harness="claude-code", pid=os.getpid())
        res = self.store.claim_files(ghost.handle, ghost.instance_id, ["app.py"], reason="editing")
        self.assertTrue(res["ok"])

        conn = self.store._connect()
        try:
            conn.execute("UPDATE agents SET pid = 99999999 WHERE instance_id = ?", (ghost.instance_id,))
        finally:
            conn.close()

        # Next live agent reaps the dead process and inherits both handle and lock cleanly
        live = self.store.join("claude", harness="claude-code", pid=os.getpid())
        self.assertEqual(live.handle, "claude")
        claim = self.store.claim_files(live.handle, live.instance_id, ["app.py"], reason="takeover")
        self.assertTrue(claim["ok"])
        self.assertEqual(claim["claimed"], ["app.py"])

    def test_messages_ordering_filtering_and_replies(self) -> None:
        agy = self.store.join("antigravity", harness="antigravity")
        cc = self.store.join("claude", harness="claude-code")

        m1 = self.store.post_message(
            agy.handle,
            "Refactored OAuth views, please review.",
            recipient="@claude",
            kind="review",
            files=["./core/views.py"],
            sender_instance_id=agy.instance_id,
        )
        m2 = self.store.post_message(
            cc.handle,
            "Looks solid, one rate-limit edge case on line 142.",
            recipient="antigravity",
            kind="bug",
            reply_to_seq=m1["seq"],
            sender_instance_id=cc.instance_id,
        )
        m3 = self.store.post_message(agy.handle, "Broadcast update", recipient="all", sender_instance_id=agy.instance_id)

        self.assertEqual([m1["seq"], m2["seq"], m3["seq"]], [1, 2, 3])
        self.assertEqual(m1["files"], ["core/views.py"])
        self.assertEqual(m2["reply_to_seq"], 1)

        for_claude = self.store.read_messages(since_seq=0, for_handle="claude", exclude_sender_instance=cc.instance_id)
        self.assertEqual([m["seq"] for m in for_claude], [1, 3])

        direct_only = self.store.read_messages(
            since_seq=0,
            for_handle="claude",
            exclude_sender_instance=cc.instance_id,
            include_broadcasts=False,
        )
        self.assertEqual([m["seq"] for m in direct_only], [1])

        # Addressing by registered external session_id resolves to the agent's handle
        cc_with_sid = self.store.join(
            "claude",
            harness="claude-code",
            session_id="sess_9f2a_claude_xyz",
            instance_id=cc.instance_id,
        )
        m4 = self.store.post_message(
            agy.handle,
            "Targeted by session ID!",
            recipient="sess_9f2a_claude_xyz",
            sender_instance_id=agy.instance_id,
        )
        self.assertEqual(m4["to"], cc_with_sid.handle)

        with self.assertRaises(ValueError):
            self.store.post_message("claude", "bad reply", reply_to_seq=999)

    def test_atomic_file_claim_conflict_and_force(self) -> None:
        agy = self.store.join("antigravity", harness="antigravity")
        cc = self.store.join("claude", harness="claude-code")

        r1 = self.store.claim_files(agy.handle, agy.instance_id, ["core/views.py"], reason="refactor")
        self.assertTrue(r1["ok"])

        # Attempting to claim an overlapping set fails atomically (core/urls.py is NOT claimed)
        r2 = self.store.claim_files(cc.handle, cc.instance_id, ["core/views.py", "core/urls.py"], reason="routes")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["claimed"], [])
        self.assertEqual(len(r2["conflicts"]), 1)
        self.assertEqual(r2["conflicts"][0]["owner"], "antigravity")

        st = self.store.status()
        self.assertEqual([c["path"] for c in st["file_claims"]], ["core/views.py"])

        # Force override transfers ownership cleanly
        r3 = self.store.claim_files(cc.handle, cc.instance_id, ["core/views.py"], reason="urgent fix", force=True)
        self.assertTrue(r3["ok"])
        st2 = self.store.status()
        self.assertEqual(st2["file_claims"][0]["owner"], "claude")

        released = self.store.release_files(cc.instance_id)
        self.assertEqual(released, ["core/views.py"])
        self.assertEqual(self.store.status()["file_claims"], [])

    def test_wait_timeout_clean(self) -> None:
        cc = self.store.join("claude", harness="claude-code")
        t0 = time.monotonic()
        res = self.store.wait_for_messages(
            for_handle=cc.handle,
            since_seq=0,
            instance_id=cc.instance_id,
            timeout_sec=0.2,
            poll_interval_sec=0.05,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["messages"], [])
        self.assertGreaterEqual(elapsed, 0.15)


if __name__ == "__main__":
    unittest.main()
