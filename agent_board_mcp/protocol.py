"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any, TextIO

from agent_board_mcp import __version__
from agent_board_mcp.store import VALID_KINDS, AgentSession, BoardStore

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "join_board",
        "description": (
            "Register or update this agent session on the shared local board. "
            "Returns your assigned handle (auto-suffixed if another live session uses the same name) "
            "and current board status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {
                    "type": "string",
                    "description": "Preferred short handle (e.g. 'antigravity', 'claude', 'reviewer').",
                },
                "harness": {
                    "type": "string",
                    "description": "Harness name (e.g. 'antigravity', 'claude-code', 'cursor', 'gemini-cli').",
                },
                "role": {
                    "type": "string",
                    "description": "Brief summary of what this agent owns (e.g. 'backend + tests').",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional external harness conversation/session ID (peers can address you by handle or session_id).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "post_message",
        "description": (
            "Post a message to the shared board addressed to another agent handle (e.g. 'claude', "
            "'antigravity') or 'all'. Leading '@' is stripped automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "body": {
                    "type": "string",
                    "description": "Message body (handoff notes, review findings, question, or status update).",
                },
                "to": {
                    "type": "string",
                    "description": "Recipient handle (e.g. 'claude', 'antigravity'), registered session_id, or 'all'. Default: 'all'.",
                    "default": "all",
                },
                "kind": {
                    "type": "string",
                    "enum": list(VALID_KINDS),
                    "description": "Optional message type.",
                    "default": "message",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of workspace-relative file paths referenced by this message.",
                },
                "reply_to_seq": {
                    "type": "integer",
                    "description": "Optional sequence number of an earlier message you are replying to.",
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_board",
        "description": (
            "Read messages from the shared board in sequence order after since_seq. "
            "Pass since_seq=0 to read from the beginning."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_seq": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Return messages with seq strictly greater than this value.",
                },
                "addressed_to_me": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, return only messages addressed to your handle or 'all'.",
                },
                "include_self": {
                    "type": "boolean",
                    "default": True,
                    "description": "If false, exclude messages posted by this session.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 50,
                    "description": "Maximum number of messages to return.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wait_for_message",
        "description": (
            "Wait (long-poll) for a new message addressed to your handle or 'all' after since_seq. "
            "Wakes immediately when another harness posts to the shared SQLite board, or returns "
            "timed_out=true cleanly when timeout_sec elapses."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_seq": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Wait for messages with seq strictly greater than this value.",
                },
                "timeout_sec": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 300,
                    "default": 45,
                    "description": "Maximum seconds to wait before returning timed_out=true (default 45, max 300).",
                },
                "include_broadcasts": {
                    "type": "boolean",
                    "default": True,
                    "description": "Wake on messages addressed to 'all' as well as your handle.",
                },
            },
            "required": ["since_seq"],
            "additionalProperties": False,
        },
    },
    {
        "name": "claim_files",
        "description": (
            "Atomically claim advisory locks on workspace-relative file paths so two harnesses "
            "do not edit the same file simultaneously. Fails without claiming anything if another "
            "live agent holds a conflicting claim (unless force=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Workspace-relative file paths to claim (e.g. ['core/views.py']).",
                },
                "reason": {
                    "type": "string",
                    "description": "Short note on what you are editing.",
                },
                "ttl_sec": {
                    "type": "number",
                    "minimum": 30,
                    "maximum": 86400,
                    "description": "Lock expiry in seconds (default 1800).",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Override an existing claim held by another agent.",
                },
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "release_files",
        "description": "Release specific claimed file paths, or omit paths to release all claims held by this session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of paths to release. Omit to release all your claims.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "board_status",
        "description": "Inspect who is currently active on the board, active file claims, and the latest message sequence.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]

RESOURCE_DEFINITIONS: list[dict[str, Any]] = [
    {
        "uri": "board://status",
        "name": "Board Status & Roster",
        "description": "Live JSON snapshot of active agents, file claims, and latest sequence number.",
        "mimeType": "application/json",
    },
    {
        "uri": "board://messages",
        "name": "Recent Board Messages",
        "description": "Latest 50 messages posted to the shared board.",
        "mimeType": "application/json",
    },
]


class MCPServer:
    """Line-delimited JSON-RPC 2.0 MCP server over stdio."""

    def __init__(
        self,
        store: BoardStore,
        *,
        default_handle: str = "agent",
        default_harness: str = "unknown",
        default_role: str = "",
        auto_join: bool = True,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> None:
        self.store = store
        self.default_handle = default_handle
        self.default_harness = default_harness
        self.default_role = default_role
        self.auto_join = auto_join
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self.session: AgentSession | None = None

    def _ensure_session(self) -> AgentSession:
        if self.session is None:
            self.session = self.store.join(
                self.default_handle,
                harness=self.default_harness,
                role=self.default_role,
            )
        return self.session

    def _write_response(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self.stdout.write(line + "\n")
        self.stdout.flush()

    def _ok(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        err_obj: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err_obj["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err_obj}

    def _tool_result(self, payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, indent=2, ensure_ascii=False),
                }
            ],
            "isError": is_error,
        }

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request/notification. Returns None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid JSON-RPC 2.0 request.")

        method = msg.get("method")
        req_id = msg.get("id")
        is_notification = "id" not in msg
        params = msg.get("params") or {}

        if not isinstance(method, str):
            return None if is_notification else self._err(req_id, -32600, "Missing or invalid method.")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_version = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = (
                client_version
                if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[-1]
            )
            if self.auto_join:
                self._ensure_session()
            return self._ok(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": "agent-board-mcp",
                        "version": __version__,
                    },
                    "instructions": (
                        f"You are connected to a shared local multi-agent message board "
                        f"at {self.store.db_path}. Your default handle is "
                        f"'{self.session.handle if self.session else self.default_handle}'. "
                        "Use board_status to see other connected harnesses, claim_files before editing "
                        "shared files, post_message to hand off work, and read_board or wait_for_message "
                        "to receive replies."
                    ),
                },
            )

        if method == "ping":
            if self.session:
                self.store.heartbeat(self.session.instance_id)
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict):
                return self._err(req_id, -32602, "tools/call params must be an object.")
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(args, dict):
                return self._err(req_id, -32602, "tools/call requires string 'name' and object 'arguments'.")
            return self._ok(req_id, self._dispatch_tool(name, args))

        if method == "resources/list":
            return self._ok(req_id, {"resources": RESOURCE_DEFINITIONS})

        if method == "resources/read":
            uri = params.get("uri") if isinstance(params, dict) else None
            if uri == "board://status":
                data = self.store.status()
            elif uri == "board://messages":
                data = {"messages": self.store.read_messages(since_seq=0, limit=50)}
            else:
                return self._err(req_id, -32602, f"Unknown resource URI: {uri!r}")
            return self._ok(
                req_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(data, indent=2, ensure_ascii=False),
                        }
                    ]
                },
            )

        if is_notification:
            return None
        return self._err(req_id, -32601, f"Method not found: {method}")

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "join_board":
                current_inst = self.session.instance_id if self.session else None
                handle = str(args.get("handle") or (self.session.handle if self.session else self.default_handle))
                harness = str(args.get("harness") or (self.session.harness if self.session else self.default_harness))
                role = str(args.get("role") if "role" in args else (self.session.role if self.session else self.default_role))
                session_id = str(
                    args.get("session_id")
                    if "session_id" in args
                    else (self.session.session_id if self.session else "")
                )
                self.session = self.store.join(
                    handle,
                    harness=harness,
                    role=role,
                    session_id=session_id,
                    instance_id=current_inst,
                )
                st = self.store.status()
                return self._tool_result(
                    {
                        "joined": True,
                        "your_handle": self.session.handle,
                        "harness": self.session.harness,
                        "role": self.session.role,
                        "session_id": self.session.session_id,
                        "latest_seq": st["latest_seq"],
                        "agents": st["agents"],
                    }
                )

            sess = self._ensure_session()

            if name == "post_message":
                body = args.get("body")
                if not isinstance(body, str) or not body.strip():
                    raise ValueError("body must be a non-empty string.")
                msg = self.store.post_message(
                    sess.handle,
                    body,
                    recipient=str(args.get("to") or "all"),
                    kind=str(args.get("kind") or "message"),
                    files=args.get("files") if isinstance(args.get("files"), list) else None,
                    reply_to_seq=int(args["reply_to_seq"]) if args.get("reply_to_seq") is not None else None,
                    sender_instance_id=sess.instance_id,
                )
                return self._tool_result({"posted": True, "message": msg})

            if name == "read_board":
                self.store.heartbeat(sess.instance_id)
                since_seq = int(args.get("since_seq", 0))
                addressed = bool(args.get("addressed_to_me", False))
                include_self = bool(args.get("include_self", True))
                limit = int(args.get("limit", 50))
                msgs = self.store.read_messages(
                    since_seq=since_seq,
                    for_handle=sess.handle if addressed else None,
                    exclude_sender_instance=None if include_self else sess.instance_id,
                    limit=limit,
                )
                latest = msgs[-1]["seq"] if msgs else self.store.latest_seq()
                return self._tool_result(
                    {
                        "your_handle": sess.handle,
                        "latest_seq": latest,
                        "count": len(msgs),
                        "messages": msgs,
                    }
                )

            if name == "wait_for_message":
                if "since_seq" not in args:
                    raise ValueError("since_seq is required.")
                res = self.store.wait_for_messages(
                    for_handle=sess.handle,
                    since_seq=int(args["since_seq"]),
                    instance_id=sess.instance_id,
                    include_broadcasts=bool(args.get("include_broadcasts", True)),
                    timeout_sec=float(args.get("timeout_sec", 45.0)),
                )
                res["your_handle"] = sess.handle
                return self._tool_result(res)

            if name == "claim_files":
                paths = args.get("paths")
                if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                    raise ValueError("paths must be an array of file path strings.")
                res = self.store.claim_files(
                    sess.handle,
                    sess.instance_id,
                    paths,
                    reason=str(args.get("reason") or ""),
                    ttl_sec=float(args["ttl_sec"]) if args.get("ttl_sec") is not None else None,
                    force=bool(args.get("force", False)),
                )
                res["your_handle"] = sess.handle
                return self._tool_result(res, is_error=not res["ok"])

            if name == "release_files":
                paths = args.get("paths")
                if paths is not None and (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)):
                    raise ValueError("paths must be an array of file path strings.")
                released = self.store.release_files(sess.instance_id, paths=paths)
                return self._tool_result({"your_handle": sess.handle, "released": released})

            if name == "board_status":
                self.store.heartbeat(sess.instance_id)
                st = self.store.status()
                st["your_handle"] = sess.handle
                return self._tool_result(st)

            return self._tool_result({"error": f"Unknown tool: {name}"}, is_error=True)
        except Exception as exc:
            return self._tool_result({"error": str(exc)}, is_error=True)

    def serve_forever(self) -> None:
        """Read newline-delimited JSON-RPC messages from stdin until EOF."""
        try:
            for raw_line in self.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._write_response(self._err(None, -32700, f"Parse error: {exc}"))
                    continue
                try:
                    resp = self.handle_request(msg)
                except Exception as exc:
                    traceback.print_exc(file=self.stderr)
                    req_id = msg.get("id") if isinstance(msg, dict) else None
                    resp = self._err(req_id, -32603, f"Internal error: {exc}")
                if resp is not None:
                    self._write_response(resp)
        finally:
            if self.session is not None:
                try:
                    self.store.leave(self.session.instance_id)
                except Exception:
                    pass
