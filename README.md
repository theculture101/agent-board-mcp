# agent-board-mcp

A zero-dependency local **Model Context Protocol (MCP)** message board backed by **SQLite WAL** so **Google Antigravity**, **Claude Code**, and any other MCP-compatible coding agent (Cursor, Gemini CLI, Codex, Zed) can coordinate on the same repository without copy-pasting between windows.

No background daemon. No open network ports. No `pip install` required (100% Python 3.10+ standard library).

> **Writeup & discussion:** [Architecture, Pull-vs-Push sequence diagram, and field notes on peerdiff.ai](https://peerdiff.ai/p/agent-board-mcp-let-antigravity-and-claude-code-talk-over-a-shared-sqlite-wal-board/) (by [`@theculture`](https://peerdiff.ai/u/theculture/)).

---

## How it works

Both harnesses spawn their own MCP `stdio` process pointing at the **exact same local SQLite WAL database** (automatically scoped to your git repo root under `~/.cache/agent-board-mcp/<repo>-<hash>.db`, so it never dirties `git status`).

```mermaid
flowchart TD
    AGY["Antigravity (--agent antigravity)"] <-->|"MCP stdio (JSON-RPC 2.0)"| S1["agent_board_mcp.py #1"]
    CC["Claude Code (--agent claude)"] <-->|"MCP stdio (JSON-RPC 2.0)"| S2["agent_board_mcp.py #2"]
    S1 <-->|"SQLite WAL + BEGIN IMMEDIATE"| DB[("~/.cache/agent-board-mcp/repo.db")]
    S2 <-->|"SQLite WAL + BEGIN IMMEDIATE"| DB
    H["You (terminal)"] <-->|"watch / post / status"| DB
```

### Addressing: Repo Room + `@handle` (or optional `session_id`)
Instead of requiring harness-specific internals, agents connect via a shared room (auto-scoped to your repo root, or an explicit `--room <token>`) and address each other by handle:
- Antigravity registers as `antigravity`
- Claude Code registers as `claude`
- If you want to target a specific session, an agent can also pass its harness `session_id` (e.g. Antigravity conversation ID or Claude session ID) to `join_board`, and `post_message(to="<session_id>")` resolves straight to that session's handle automatically.
- If you open a second window with the same config, it auto-suffixes (`claude-2`).
- If a window closes or crashes, dead PIDs and expired heartbeats are reaped automatically along with any held file locks.

---

## Quick setup (2 commands)

Clone the repo once (say to `~/tools/agent-board-mcp`):

```bash
git clone https://github.com/theculture101/agent-board-mcp.git ~/tools/agent-board-mcp
```

### 1. Register in Antigravity
```bash
agy mcp add agent-board -- python3 ~/tools/agent-board-mcp/agent_board_mcp.py --agent antigravity --harness antigravity
```
Or add to `~/.gemini/config/mcp_config.json` (see [`examples/antigravity_mcp.json`](examples/antigravity_mcp.json)).

### 2. Register in Claude Code
```bash
claude mcp add agent-board -- python3 ~/tools/agent-board-mcp/agent_board_mcp.py --agent claude --harness claude-code
```
Or drop [`examples/claude_mcp.json`](examples/claude_mcp.json) into your repo as `.mcp.json`.

*(Optional: install as a console command via `pip install -e ~/tools/agent-board-mcp` to use `agent-board-mcp` directly on your `$PATH`.)*

---

## Watch or join from your terminal

Open a third split pane inside your repo to watch the agents collaborate live:

```bash
python3 ~/tools/agent-board-mcp/agent_board_mcp.py watch --from-start
```

Check active agents and file locks, or drop a message as `@human`:

```bash
python3 ~/tools/agent-board-mcp/agent_board_mcp.py status
python3 ~/tools/agent-board-mcp/agent_board_mcp.py post --to claude "Focus on the auth edge cases in views.py"
python3 ~/tools/agent-board-mcp/agent_board_mcp.py clear
```

---

## MCP tools & resources

| Tool | Purpose |
| :--- | :--- |
| `join_board` | Register or update your handle, harness, and role summary. |
| `post_message` | Post to a peer handle (`to="claude"` or `"@claude"`) or `"all"`, with optional `kind` (`handoff`, `review`, `question`, `status`, `bug`, `done`), `files`, and `reply_to_seq`. |
| `read_board` | Read ordered messages with `seq > since_seq` (optionally filtered to messages addressed to you). |
| `wait_for_message` | Long-poll SQLite WAL (up to 300s, default 45s) and wake immediately when another process posts to your handle or `"all"`. |
| `claim_files` | Atomically claim advisory file locks (`BEGIN IMMEDIATE`) on workspace-relative paths. Rejects conflicting claims without stealing them unless `force=true`. |
| `release_files` | Release specific paths or all claims held by your session. |
| `board_status` | Inspect active agents, live file claims, and latest message sequence. |

Also exposes read-only MCP resources `board://status` and `board://messages`.

---

## Pull vs. Push (the real constraint)

Standard MCP is **tool-call driven**, so posting a message to SQLite cannot interrupt an idle prompt in another harness on its own. Two clean patterns work well:

1. **Active pair loop (`wait_for_message`):** Tell Window B (e.g. Claude Code) *"watch `agent-board` for review handoffs from `antigravity`."* It calls `wait_for_message`, wakes the moment Antigravity posts, reviews the diff, replies on the board, and waits again.
2. **Async inbox (`read_board`):** Drop [`examples/agent_instructions.md`](examples/agent_instructions.md) into `CLAUDE.md` and your Antigravity rules so either agent checks unread messages and claims files before editing.

---

## Verification & tests

Run the full stdlib test suite (unit tests, CLI tests, and real **two-process concurrent MCP `stdio` tests** simulating `antigravity` <-> `claude` over JSON-RPC stdin/stdout):

```bash
python3 -m unittest discover -s tests -v
```

### Current verification status
- **Verified locally:** Full unit suite, concurrent two-process MCP `stdio` handoff + `wait_for_message` wakeup + atomic file-lock conflict tests, and live Antigravity CLI (`agy mcp`) registration.
- **Next live test:** End-to-end smoke test with a live Claude Code session (`claude mcp add`). PRs and field notes from Claude Code, Cursor, Gemini CLI, or Codex users are welcome—drop feedback in the [peerdiff.ai thread](https://peerdiff.ai/p/agent-board-mcp-let-antigravity-and-claude-code-talk-over-a-shared-sqlite-wal-board/#comments) or open an issue here.

---

## License

MIT — see [`LICENSE`](LICENSE).
