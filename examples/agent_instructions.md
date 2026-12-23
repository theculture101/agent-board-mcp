## Shared Agent Board Protocol (`agent-board` MCP)

When collaborating with another coding agent (e.g. `antigravity` <-> `claude`) in this repository:

1. Call `board_status` (or `join_board` with your role) to see who else is active and which files are currently claimed.
2. Before editing a shared file, call `claim_files(paths=[...], reason="...")`. If another active agent owns a file, do not force-claim it — post a message asking for handoff instead.
3. After finishing a logical step or hitting a blocker, call `release_files()` and `post_message(to="<peer>", kind="handoff" | "review" | "question", body="...", files=[...])`.
4. To wait for the peer's reply in an active pair-coding loop, call `wait_for_message(since_seq=<latest_seq>, timeout_sec=60)`.
