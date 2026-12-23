"""Concurrent multi-process MCP stdio protocol tests (simulating Antigravity <-> Claude Code)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "agent_board_mcp.py"


class MCPSubprocessClient:
    """Minimal JSON-RPC 2.0 stdio client driving a real agent_board_mcp subprocess."""

    def __init__(self, db_path: Path, agent: str, harness: str, role: str = "") -> None:
        cmd = [
            sys.executable,
            str(LAUNCHER),
            "--db",
            str(db_path),
            "--agent",
            agent,
            "--harness",
            harness,
        ]
        if role:
            cmd.extend(["--role", role])
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._next_id = 1

    def send(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> dict[str, Any] | None:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notify:
            req_id = self._next_id
            self._next_id += 1
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        line = self.proc.stdout.readline()
        if not line:
            stderr_txt = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={stderr_txt!r}")
        return json.loads(line)

    def initialize(self, version: str = "2025-03-26") -> dict[str, Any]:
        resp = self.send(
            "initialize",
            {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "test-harness", "version": "1.0"},
            },
        )
        assert resp is not None
        self.send("notifications/initialized", {}, notify=True)
        return resp

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
        resp = self.send("tools/call", {"name": name, "arguments": arguments or {}})
        assert resp is not None
        result = resp["result"]
        data = json.loads(result["content"][0]["text"])
        return data, bool(result.get("isError", False))

    def close(self) -> int:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        rc = self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        return rc


class MultiProcessMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "shared-board.db"
        self.clients: list[MCPSubprocessClient] = []

    def tearDown(self) -> None:
        for c in self.clients:
            try:
                c.close()
            except Exception:
                c.proc.kill()
        self.tmp.cleanup()

    def _spawn(self, agent: str, harness: str, role: str = "") -> MCPSubprocessClient:
        c = MCPSubprocessClient(self.db_path, agent, harness, role=role)
        self.clients.append(c)
        return c

    def test_two_harnesses_handshake_wait_wakeup_and_file_locks(self) -> None:
        agy = self._spawn("antigravity", "antigravity", role="backend")
        claude = self._spawn("claude", "claude-code", role="reviewer")

        init_agy = agy.initialize("2025-03-26")
        init_cc = claude.initialize("2024-11-05")
        self.assertEqual(init_agy["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_cc["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init_agy["result"]["serverInfo"]["name"], "agent-board-mcp")

        # tools/list + resources/list + ping
        tools_resp = agy.send("tools/list")
        assert tools_resp is not None
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertEqual(
            tool_names,
            {
                "join_board",
                "post_message",
                "read_board",
                "wait_for_message",
                "claim_files",
                "release_files",
                "board_status",
            },
        )
        self.assertEqual(agy.send("ping")["result"], {})

        # Both agents see each other in board_status
        st, is_err = claude.call_tool("board_status")
        self.assertFalse(is_err)
        self.assertEqual({a["handle"] for a in st["agents"]}, {"antigravity", "claude"})

        # Antigravity claims core/views.py; Claude's overlapping claim is rejected cleanly
        claim_a, err_a = agy.call_tool("claim_files", {"paths": ["core/views.py"], "reason": "auth fix"})
        self.assertFalse(err_a)
        self.assertTrue(claim_a["ok"])

        claim_c, err_c = claude.call_tool("claim_files", {"paths": ["core/views.py", "core/urls.py"]})
        self.assertTrue(err_c)
        self.assertFalse(claim_c["ok"])
        self.assertEqual(claim_c["conflicts"][0]["owner"], "antigravity")

        # Claude starts waiting for a message in a separate thread while Antigravity posts across processes
        wait_result: dict[str, Any] = {}

        def _claude_wait() -> None:
            t0 = time.monotonic()
            data, err = claude.call_tool("wait_for_message", {"since_seq": 0, "timeout_sec": 5})
            wait_result["data"] = data
            wait_result["err"] = err
            wait_result["elapsed"] = time.monotonic() - t0

        t = threading.Thread(target=_claude_wait)
        t.start()
        time.sleep(0.25)

        posted, post_err = agy.call_tool(
            "post_message",
            {
                "to": "@claude",
                "kind": "review",
                "body": "Auth fix ready in core/views.py — PTAL.",
                "files": ["core/views.py"],
            },
        )
        self.assertFalse(post_err)
        self.assertTrue(posted["posted"])
        seq1 = posted["message"]["seq"]

        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertFalse(wait_result["err"])
        self.assertFalse(wait_result["data"]["timed_out"])
        self.assertLess(wait_result["elapsed"], 2.5)
        self.assertEqual(wait_result["data"]["messages"][0]["seq"], seq1)
        self.assertEqual(wait_result["data"]["messages"][0]["sender"], "antigravity")

        # Claude replies and reads MCP resources
        reply, rep_err = claude.call_tool(
            "post_message",
            {
                "to": "antigravity",
                "kind": "done",
                "body": "LGTM, zero issues found.",
                "reply_to_seq": seq1,
            },
        )
        self.assertFalse(rep_err)
        self.assertEqual(reply["message"]["reply_to_seq"], seq1)

        inbox, inbox_err = agy.call_tool("read_board", {"since_seq": seq1, "addressed_to_me": True})
        self.assertFalse(inbox_err)
        self.assertEqual(inbox["count"], 1)
        self.assertEqual(inbox["messages"][0]["sender"], "claude")

        res_list = claude.send("resources/list")
        assert res_list is not None
        self.assertEqual({r["uri"] for r in res_list["result"]["resources"]}, {"board://status", "board://messages"})
        res_read = claude.send("resources/read", {"uri": "board://messages"})
        assert res_read is not None
        res_msgs = json.loads(res_read["result"]["contents"][0]["text"])["messages"]
        self.assertEqual(len(res_msgs), 2)

        # When Antigravity closes stdin cleanly, its session & file claim auto-release
        rc_agy = agy.close()
        self.clients.remove(agy)
        self.assertEqual(rc_agy, 0)

        claim_c2, err_c2 = claude.call_tool("claim_files", {"paths": ["core/views.py"]})
        self.assertFalse(err_c2)
        self.assertTrue(claim_c2["ok"])

    def test_jsonrpc_error_handling(self) -> None:
        agy = self._spawn("antigravity", "antigravity")
        agy.initialize()

        # Unknown method -> -32601
        bad_method = agy.send("nonexistent/method")
        assert bad_method is not None
        self.assertEqual(bad_method["error"]["code"], -32601)

        # Unknown resource -> -32602
        bad_res = agy.send("resources/read", {"uri": "board://nope"})
        assert bad_res is not None
        self.assertEqual(bad_res["error"]["code"], -32602)

        # Unknown tool -> tool isError=True
        err_data, is_err = agy.call_tool("no_such_tool", {})
        self.assertTrue(is_err)
        self.assertIn("Unknown tool", err_data["error"])

        # Malformed JSON -> -32700 parse error without crashing server
        assert agy.proc.stdin is not None and agy.proc.stdout is not None
        agy.proc.stdin.write("{broken json\n")
        agy.proc.stdin.flush()
        parse_err = json.loads(agy.proc.stdout.readline())
        self.assertEqual(parse_err["error"]["code"], -32700)

        # Server still responds cleanly afterward
        self.assertEqual(agy.send("ping")["result"], {})


if __name__ == "__main__":
    unittest.main()
