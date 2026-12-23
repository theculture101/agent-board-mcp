"""CLI entrypoint: MCP stdio server plus human companion commands (watch, post, status, clear)."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Sequence

from agent_board_mcp import __version__
from agent_board_mcp.protocol import MCPServer
from agent_board_mcp.store import VALID_KINDS, BoardStore, default_db_path


def _resolve_store(args: argparse.Namespace) -> BoardStore:
    if getattr(args, "db", None):
        db = Path(args.db)
    elif os.environ.get("AGENT_BOARD_DB"):
        db = Path(os.environ["AGENT_BOARD_DB"])
    else:
        room = getattr(args, "room", None) or os.environ.get("AGENT_BOARD_ROOM")
        db = default_db_path(room=room)
    return BoardStore(db)


def _format_message(msg: dict) -> str:
    ts = _dt.datetime.fromtimestamp(msg["created_at"]).strftime("%H:%M:%S")
    kind_tag = f" [{msg['kind']}]" if msg.get("kind") and msg["kind"] != "message" else ""
    reply_tag = f" (re:#{msg['reply_to_seq']})" if msg.get("reply_to_seq") else ""
    files_tag = f"  files={', '.join(msg['files'])}" if msg.get("files") else ""
    header = f"#{msg['seq']} {ts} @{msg['sender']} -> @{msg['to']}{kind_tag}{reply_tag}{files_tag}"
    return f"{header}\n  {msg['body']}"


def _cmd_serve(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    handle = getattr(args, "agent", None) or os.environ.get("AGENT_BOARD_HANDLE") or "agent"
    harness = getattr(args, "harness", None) or os.environ.get("AGENT_BOARD_HARNESS") or handle
    role = getattr(args, "role", None) or os.environ.get("AGENT_BOARD_ROLE") or ""
    server = MCPServer(
        store,
        default_handle=handle,
        default_harness=harness,
        default_role=role,
        auto_join=True,
    )

    def _on_term(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_term)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    print(f"Watching board: {store.db_path} (Ctrl+C to stop)", flush=True)
    since = 0 if args.from_start else max(0, store.latest_seq() - args.tail)
    try:
        while True:
            msgs = store.read_messages(since_seq=since, limit=100)
            for msg in msgs:
                print(_format_message(msg), flush=True)
                since = msg["seq"]
            if args.once:
                return 0
            time.sleep(0.25)
    except KeyboardInterrupt:
        return 0


def _cmd_post(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    body = " ".join(args.message).strip()
    if not body:
        print("Error: message cannot be empty.", file=sys.stderr)
        return 2
    msg = store.post_message(
        args.sender,
        body,
        recipient=args.to,
        kind=args.kind,
        files=args.file or [],
        reply_to_seq=args.reply_to,
    )
    if args.json:
        print(json.dumps(msg, indent=2))
    else:
        print(_format_message(msg))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    st = store.status()
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print(f"Board DB:  {st['db_path']}")
    print(f"Messages:  {st['message_count']} (latest seq #{st['latest_seq']})")
    print("Agents:")
    if st["agents"]:
        for a in st["agents"]:
            role_part = f" — {a['role']}" if a["role"] else ""
            print(f"  @{a['handle']} ({a['harness']}, {a['status']}, seen {a['last_seen_sec_ago']}s ago){role_part}")
    else:
        print("  (none active)")
    print("File claims:")
    if st["file_claims"]:
        for c in st["file_claims"]:
            reason_part = f" ({c['reason']})" if c["reason"] else ""
            print(f"  {c['path']} -> @{c['owner']}{reason_part} [{c['expires_in_sec']}s left]")
    else:
        print("  (none)")
    return 0


def _cmd_clear(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    res = store.clear()
    print(f"Cleared {res['deleted_messages']} message(s) and {res['deleted_claims']} file claim(s) from {store.db_path}.")
    return 0


def _cmd_path(args: argparse.Namespace) -> int:
    store = _resolve_store(args)
    print(store.db_path)
    return 0


def _add_common_board_flags(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    kw = {"default": argparse.SUPPRESS} if suppress_default else {}
    parser.add_argument("--db", help="Explicit SQLite DB file path (overrides workspace auto-scoping).", **kw)
    parser.add_argument("--room", help="Optional named room (overrides workspace auto-scoping).", **kw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-board-mcp",
        description="Zero-dependency SQLite WAL MCP message board for Antigravity, Claude Code, and any MCP agent.",
    )
    parser.add_argument("--version", action="version", version=f"agent-board-mcp {__version__}")
    _add_common_board_flags(parser)
    parser.add_argument("--agent", help="Default handle when running in MCP stdio mode (e.g. 'antigravity', 'claude').")
    parser.add_argument("--harness", help="Harness label when running in MCP stdio mode (e.g. 'antigravity', 'claude-code').")
    parser.add_argument("--role", help="Optional role summary when running in MCP stdio mode.")

    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Run the MCP JSON-RPC stdio server (default when no subcommand is given).")
    _add_common_board_flags(p_serve, suppress_default=True)
    p_serve.add_argument("--agent", default=argparse.SUPPRESS, help="Default agent handle (e.g. 'antigravity', 'claude').")
    p_serve.add_argument("--harness", default=argparse.SUPPRESS, help="Harness name (e.g. 'antigravity', 'claude-code').")
    p_serve.add_argument("--role", default=argparse.SUPPRESS, help="Optional role summary.")

    p_watch = sub.add_parser("watch", help="Live-tail messages on the shared board in your terminal.")
    _add_common_board_flags(p_watch, suppress_default=True)
    p_watch.add_argument("--from-start", action="store_true", help="Print all messages from seq #1.")
    p_watch.add_argument("--tail", type=int, default=20, help="Show last N messages on startup (default 20).")
    p_watch.add_argument("--once", action="store_true", help="Print currently available messages and exit.")

    p_post = sub.add_parser("post", help="Post a message to the board from your terminal (default sender: human).")
    _add_common_board_flags(p_post, suppress_default=True)
    p_post.add_argument("--as", dest="sender", default="human", help="Sender handle (default: human).")
    p_post.add_argument("--to", default="all", help="Recipient handle or 'all' (default: all).")
    p_post.add_argument("--kind", choices=VALID_KINDS, default="message", help="Message kind.")
    p_post.add_argument("--file", action="append", help="Attach a workspace-relative file path (repeatable).")
    p_post.add_argument("--reply-to", type=int, help="Optional message seq to reply to.")
    p_post.add_argument("--json", action="store_true", help="Output JSON.")
    p_post.add_argument("message", nargs="+", help="Message text.")

    p_status = sub.add_parser("status", help="Show active agents, file claims, and message count.")
    _add_common_board_flags(p_status, suppress_default=True)
    p_status.add_argument("--json", action="store_true", help="Output JSON.")

    p_clear = sub.add_parser("clear", help="Clear messages and file claims on this board.")
    _add_common_board_flags(p_clear, suppress_default=True)

    p_path = sub.add_parser("path", help="Print the resolved SQLite DB path for this workspace/room.")
    _add_common_board_flags(p_path, suppress_default=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "serve"
    handlers = {
        "serve": _cmd_serve,
        "watch": _cmd_watch,
        "post": _cmd_post,
        "status": _cmd_status,
        "clear": _cmd_clear,
        "path": _cmd_path,
    }
    return handlers[cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
