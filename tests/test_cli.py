"""CLI companion tests (post, status, watch --once, clear, path)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "agent_board_mcp.py"


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cli-board.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(LAUNCHER), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    def test_post_watch_status_clear_with_db_before_and_after_subcommand(self) -> None:
        # --db before subcommand
        p1 = self._run("--db", str(self.db_path), "post", "--to", "claude", "--kind", "handoff", "--json", "Check", "auth")
        data1 = json.loads(p1.stdout)
        self.assertEqual(data1["sender"], "human")
        self.assertEqual(data1["to"], "claude")
        self.assertEqual(data1["body"], "Check auth")

        # --db after subcommand
        w = self._run("watch", "--db", str(self.db_path), "--from-start", "--once")
        self.assertIn("@human -> @claude [handoff]", w.stdout)
        self.assertIn("Check auth", w.stdout)

        st = self._run("status", "--db", str(self.db_path), "--json")
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["message_count"], 1)
        self.assertEqual(st_data["latest_seq"], 1)

        path_out = self._run("path", "--db", str(self.db_path))
        self.assertEqual(Path(path_out.stdout.strip()), self.db_path.resolve())

        clr = self._run("clear", "--db", str(self.db_path))
        self.assertIn("Cleared 1 message(s)", clr.stdout)

        st2 = self._run("status", "--db", str(self.db_path), "--json")
        self.assertEqual(json.loads(st2.stdout)["message_count"], 0)


if __name__ == "__main__":
    unittest.main()
