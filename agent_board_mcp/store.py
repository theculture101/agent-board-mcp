"""SQLite WAL storage engine for cross-harness agent coordination."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_STALE_TTL_SEC = 1800  # 30 minutes without heartbeat (or dead local PID)
DEFAULT_CLAIM_TTL_SEC = 1800  # 30 minutes advisory file lock TTL
VALID_KINDS = ("message", "handoff", "review", "question", "status", "bug", "done")

_HANDLE_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def normalize_handle(raw: str, fallback: str = "agent") -> str:
    """Normalize an agent handle (strips leading '@', lowercases, keeps safe chars)."""
    cleaned = (raw or "").strip().lstrip("@").lower()
    cleaned = _HANDLE_CLEAN_RE.sub("-", cleaned).strip("-._")
    if not cleaned:
        cleaned = fallback
    return cleaned[:48]


def normalize_recipient(raw: str | None) -> str:
    """Normalize a message recipient ('all' or a normalized agent handle)."""
    cleaned = (raw or "").strip().lstrip("@").lower()
    if not cleaned or cleaned in {"all", "*", "everyone", "board"}:
        return "all"
    return normalize_handle(cleaned, fallback="all")


def normalize_rel_path(raw: str) -> str:
    """Normalize a workspace-relative path for advisory file claims."""
    text = (raw or "").strip().replace("\\", "/")
    if not text:
        raise ValueError("File path cannot be empty.")
    # Strip leading ./ segments while rejecting traversal outside workspace.
    norm = posixpath.normpath(text).lstrip("/")
    if norm in {"", "."} or norm == ".." or norm.startswith("../"):
        raise ValueError(f"Path must be relative to the workspace root: {raw!r}")
    return norm


def resolve_workspace_root(cwd: str | Path | None = None) -> Path:
    """Resolve the git top-level directory for cwd, falling back to resolved cwd."""
    base = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    try:
        out = subprocess.check_output(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
        if out:
            return Path(out).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return base


def default_db_path(room: str | None = None, cwd: str | Path | None = None) -> Path:
    """Return a clean cache DB path scoped to the repo root (or explicit room)."""
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    board_dir = cache_home / "agent-board-mcp"
    if room:
        safe_room = normalize_handle(room, fallback="default")
        digest = hashlib.sha256(room.encode("utf-8")).hexdigest()[:8]
        return board_dir / f"room-{safe_room}-{digest}.db"
    root = resolve_workspace_root(cwd)
    slug = normalize_handle(root.name, fallback="workspace")
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:10]
    return board_dir / f"{slug}-{digest}.db"


def _pid_is_alive(pid: int | None) -> bool:
    """Return True if a local PID is still running (or cannot be determined)."""
    if not pid or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agents (
    instance_id TEXT PRIMARY KEY,
    handle TEXT NOT NULL UNIQUE,
    base_handle TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'unknown',
    role TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    pid INTEGER NOT NULL DEFAULT 0,
    hostname TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    last_seen_at REAL NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_handle TEXT NOT NULL,
    sender_instance_id TEXT NOT NULL DEFAULT '',
    recipient TEXT NOT NULL DEFAULT 'all',
    kind TEXT NOT NULL DEFAULT 'message',
    body TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    reply_to_seq INTEGER,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_recipient_seq ON messages(recipient, seq);
CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq);

CREATE TABLE IF NOT EXISTS file_claims (
    path TEXT PRIMARY KEY,
    owner_handle TEXT NOT NULL,
    owner_instance_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    claimed_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class AgentSession:
    instance_id: str
    handle: str
    base_handle: str
    harness: str
    role: str
    session_id: str = ""


class BoardStore:
    """Concurrency-safe SQLite WAL board shared across multiple MCP processes."""

    def __init__(
        self,
        db_path: str | Path,
        stale_ttl_sec: float = DEFAULT_STALE_TTL_SEC,
        claim_ttl_sec: float = DEFAULT_CLAIM_TTL_SEC,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.stale_ttl_sec = float(stale_ttl_sec)
        self.claim_ttl_sec = float(claim_ttl_sec)
        self.hostname = os.uname().nodename if hasattr(os, "uname") else ""
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(agents)").fetchall()}
            if "session_id" not in cols:
                conn.execute("ALTER TABLE agents ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
        finally:
            conn.close()

    def _reap_stale_locked(self, conn: sqlite3.Connection, now: float) -> list[str]:
        """Remove dead/stale agents and expired file claims inside an active write tx."""
        cutoff = now - self.stale_ttl_sec
        rows = conn.execute(
            "SELECT instance_id, handle, pid, hostname, last_seen_at FROM agents"
        ).fetchall()
        stale_ids: list[str] = []
        stale_handles: list[str] = []
        for row in rows:
            expired = float(row["last_seen_at"]) < cutoff
            same_host = bool(self.hostname and row["hostname"] == self.hostname)
            dead_pid = same_host and int(row["pid"]) > 0 and not _pid_is_alive(int(row["pid"]))
            if expired or dead_pid:
                stale_ids.append(row["instance_id"])
                stale_handles.append(row["handle"])

        if stale_ids:
            placeholders = ",".join("?" for _ in stale_ids)
            conn.execute(f"DELETE FROM file_claims WHERE owner_instance_id IN ({placeholders})", stale_ids)
            conn.execute(f"DELETE FROM agents WHERE instance_id IN ({placeholders})", stale_ids)

        conn.execute(
            "DELETE FROM file_claims WHERE expires_at <= ? OR owner_instance_id NOT IN (SELECT instance_id FROM agents)",
            (now,),
        )
        return stale_handles

    def join(
        self,
        handle: str,
        *,
        harness: str = "unknown",
        role: str = "",
        session_id: str = "",
        instance_id: str | None = None,
        pid: int | None = None,
    ) -> AgentSession:
        """Register or update an agent session, auto-suffixing on live handle collisions."""
        base = normalize_handle(handle, fallback="agent")
        inst = instance_id or uuid.uuid4().hex
        proc_pid = os.getpid() if pid is None else int(pid)
        clean_sid = (session_id or "").strip()[:128]
        now = time.time()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._reap_stale_locked(conn, now)

            existing = conn.execute(
                "SELECT instance_id, handle, base_handle FROM agents WHERE instance_id = ?",
                (inst,),
            ).fetchone()

            if existing:
                current_handle = existing["handle"]
                chosen = current_handle
                if base != existing["base_handle"]:
                    chosen = self._pick_unique_handle_locked(conn, base, exclude_instance=inst)
                conn.execute(
                    """
                    UPDATE agents
                    SET handle = ?, base_handle = ?, harness = ?, role = ?, session_id = ?,
                        pid = ?, hostname = ?, status = 'active', last_seen_at = ?
                    WHERE instance_id = ?
                    """,
                    (chosen, base, harness.strip() or "unknown", role.strip(), clean_sid, proc_pid, self.hostname, now, inst),
                )
                if chosen != current_handle:
                    conn.execute(
                        "UPDATE file_claims SET owner_handle = ? WHERE owner_instance_id = ?",
                        (chosen, inst),
                    )
            else:
                chosen = self._pick_unique_handle_locked(conn, base)
                conn.execute(
                    """
                    INSERT INTO agents (
                        instance_id, handle, base_handle, harness, role, session_id,
                        pid, hostname, status, last_seen_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (inst, chosen, base, harness.strip() or "unknown", role.strip(), clean_sid, proc_pid, self.hostname, now, now),
                )
            conn.execute("COMMIT")
            return AgentSession(
                instance_id=inst,
                handle=chosen,
                base_handle=base,
                harness=harness.strip() or "unknown",
                role=role.strip(),
                session_id=clean_sid,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _pick_unique_handle_locked(
        self,
        conn: sqlite3.Connection,
        base: str,
        exclude_instance: str | None = None,
    ) -> str:
        taken = {
            row["handle"]
            for row in conn.execute("SELECT instance_id, handle FROM agents").fetchall()
            if row["instance_id"] != exclude_instance
        }
        if base not in taken:
            return base
        idx = 2
        while f"{base}-{idx}" in taken:
            idx += 1
        return f"{base}-{idx}"

    def heartbeat(self, instance_id: str, status: str | None = None) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if status:
                conn.execute(
                    "UPDATE agents SET last_seen_at = ?, status = ? WHERE instance_id = ?",
                    (now, status, instance_id),
                )
            else:
                conn.execute(
                    "UPDATE agents SET last_seen_at = ? WHERE instance_id = ?",
                    (now, instance_id),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def leave(self, instance_id: str) -> None:
        """Remove an agent session and release any file claims it holds."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM file_claims WHERE owner_instance_id = ?", (instance_id,))
            conn.execute("DELETE FROM agents WHERE instance_id = ?", (instance_id,))
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def post_message(
        self,
        sender_handle: str,
        body: str,
        *,
        recipient: str = "all",
        kind: str = "message",
        files: list[str] | None = None,
        reply_to_seq: int | None = None,
        sender_instance_id: str = "",
    ) -> dict[str, Any]:
        text = (body or "").strip()
        if not text:
            raise ValueError("Message body cannot be empty.")
        clean_sender = normalize_handle(sender_handle, fallback="human")
        clean_recipient = normalize_recipient(recipient)
        clean_kind = (kind or "message").strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ValueError(f"Invalid kind {kind!r}. Choose one of: {', '.join(VALID_KINDS)}.")

        clean_files: list[str] = []
        for f in files or []:
            if isinstance(f, str) and f.strip():
                clean_files.append(normalize_rel_path(f))

        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            raw_recip = (recipient or "").strip().lstrip("@")
            if raw_recip and clean_recipient != "all":
                matched = conn.execute(
                    "SELECT handle FROM agents WHERE session_id = ? AND session_id != '' LIMIT 1",
                    (raw_recip,),
                ).fetchone()
                if matched:
                    clean_recipient = matched["handle"]
            if reply_to_seq is not None:
                exists = conn.execute("SELECT 1 FROM messages WHERE seq = ?", (int(reply_to_seq),)).fetchone()
                if not exists:
                    raise ValueError(f"reply_to_seq={reply_to_seq} does not exist on this board.")
            cur = conn.execute(
                """
                INSERT INTO messages (
                    sender_handle, sender_instance_id, recipient, kind,
                    body, files_json, reply_to_seq, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_sender,
                    sender_instance_id,
                    clean_recipient,
                    clean_kind,
                    text,
                    json.dumps(clean_files),
                    int(reply_to_seq) if reply_to_seq is not None else None,
                    now,
                ),
            )
            seq = int(cur.lastrowid)
            if sender_instance_id:
                conn.execute(
                    "UPDATE agents SET last_seen_at = ?, status = 'active' WHERE instance_id = ?",
                    (now, sender_instance_id),
                )
            conn.execute("COMMIT")
            return {
                "seq": seq,
                "sender": clean_sender,
                "to": clean_recipient,
                "kind": clean_kind,
                "body": text,
                "files": clean_files,
                "reply_to_seq": int(reply_to_seq) if reply_to_seq is not None else None,
                "created_at": now,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": int(row["seq"]),
            "sender": row["sender_handle"],
            "to": row["recipient"],
            "kind": row["kind"],
            "body": row["body"],
            "files": json.loads(row["files_json"] or "[]"),
            "reply_to_seq": int(row["reply_to_seq"]) if row["reply_to_seq"] is not None else None,
            "created_at": float(row["created_at"]),
        }

    def latest_seq(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS latest FROM messages").fetchone()
            return int(row["latest"]) if row else 0
        finally:
            conn.close()

    def read_messages(
        self,
        *,
        since_seq: int = 0,
        for_handle: str | None = None,
        exclude_sender_instance: str | None = None,
        include_broadcasts: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Read messages strictly ordered by seq > since_seq."""
        capped_limit = max(1, min(int(limit), 200))
        clauses = ["seq > ?"]
        params: list[Any] = [int(since_seq)]

        if for_handle:
            target = normalize_handle(for_handle)
            if include_broadcasts:
                clauses.append("(recipient = ? OR recipient = 'all')")
                params.append(target)
            else:
                clauses.append("recipient = ?")
                params.append(target)

        if exclude_sender_instance:
            clauses.append("sender_instance_id != ?")
            params.append(exclude_sender_instance)

        sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        params.append(capped_limit)

        conn = self._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_message(r) for r in rows]
        finally:
            conn.close()

    def wait_for_messages(
        self,
        *,
        for_handle: str,
        since_seq: int,
        instance_id: str | None = None,
        include_broadcasts: bool = True,
        timeout_sec: float = 45.0,
        poll_interval_sec: float = 0.15,
    ) -> dict[str, Any]:
        """Long-poll SQLite WAL until a matching message arrives or timeout expires."""
        capped_timeout = max(0.0, min(float(timeout_sec), 300.0))
        deadline = time.monotonic() + capped_timeout
        last_hb = 0.0

        if instance_id:
            self.heartbeat(instance_id, status="waiting")
            last_hb = time.monotonic()

        try:
            while True:
                msgs = self.read_messages(
                    since_seq=since_seq,
                    for_handle=for_handle,
                    exclude_sender_instance=instance_id,
                    include_broadcasts=include_broadcasts,
                    limit=50,
                )
                if msgs:
                    return {
                        "timed_out": False,
                        "latest_seq": msgs[-1]["seq"],
                        "messages": msgs,
                    }
                now_mono = time.monotonic()
                if now_mono >= deadline:
                    return {
                        "timed_out": True,
                        "latest_seq": self.latest_seq(),
                        "messages": [],
                    }
                if instance_id and (now_mono - last_hb) >= 15.0:
                    self.heartbeat(instance_id, status="waiting")
                    last_hb = now_mono
                time.sleep(min(poll_interval_sec, max(0.01, deadline - now_mono)))
        finally:
            if instance_id:
                self.heartbeat(instance_id, status="active")

    def claim_files(
        self,
        owner_handle: str,
        owner_instance_id: str,
        paths: list[str],
        *,
        reason: str = "",
        ttl_sec: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically claim relative workspace paths; fails cleanly on conflicts unless force=True."""
        if not paths:
            raise ValueError("Provide at least one file path to claim.")
        norm_paths = sorted({normalize_rel_path(p) for p in paths})
        clean_owner = normalize_handle(owner_handle, fallback="agent")
        ttl = self.claim_ttl_sec if ttl_sec is None else max(30.0, min(float(ttl_sec), 86400.0))
        now = time.time()
        expires = now + ttl

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._reap_stale_locked(conn, now)

            placeholders = ",".join("?" for _ in norm_paths)
            existing = conn.execute(
                f"SELECT path, owner_handle, owner_instance_id, reason, expires_at FROM file_claims WHERE path IN ({placeholders})",
                norm_paths,
            ).fetchall()

            conflicts = [
                {
                    "path": r["path"],
                    "owner": r["owner_handle"],
                    "reason": r["reason"],
                    "expires_in_sec": max(0, int(float(r["expires_at"]) - now)),
                }
                for r in existing
                if r["owner_instance_id"] != owner_instance_id
            ]

            if conflicts and not force:
                conn.execute("COMMIT")
                return {
                    "ok": False,
                    "claimed": [],
                    "conflicts": conflicts,
                }

            for path in norm_paths:
                conn.execute(
                    """
                    INSERT INTO file_claims (path, owner_handle, owner_instance_id, reason, claimed_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        owner_handle = excluded.owner_handle,
                        owner_instance_id = excluded.owner_instance_id,
                        reason = excluded.reason,
                        claimed_at = excluded.claimed_at,
                        expires_at = excluded.expires_at
                    """,
                    (path, clean_owner, owner_instance_id, reason.strip(), now, expires),
                )
            conn.execute("COMMIT")
            return {
                "ok": True,
                "claimed": norm_paths,
                "conflicts": conflicts if force else [],
                "expires_in_sec": int(ttl),
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release_files(
        self,
        owner_instance_id: str,
        paths: list[str] | None = None,
    ) -> list[str]:
        """Release specified paths (or all paths) held by this session."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if paths:
                norm_paths = sorted({normalize_rel_path(p) for p in paths})
                placeholders = ",".join("?" for _ in norm_paths)
                rows = conn.execute(
                    f"SELECT path FROM file_claims WHERE owner_instance_id = ? AND path IN ({placeholders})",
                    [owner_instance_id, *norm_paths],
                ).fetchall()
                released = [r["path"] for r in rows]
                if released:
                    rel_ph = ",".join("?" for _ in released)
                    conn.execute(
                        f"DELETE FROM file_claims WHERE owner_instance_id = ? AND path IN ({rel_ph})",
                        [owner_instance_id, *released],
                    )
            else:
                rows = conn.execute(
                    "SELECT path FROM file_claims WHERE owner_instance_id = ? ORDER BY path ASC",
                    (owner_instance_id,),
                ).fetchall()
                released = [r["path"] for r in rows]
                conn.execute("DELETE FROM file_claims WHERE owner_instance_id = ?", (owner_instance_id,))
            conn.execute("COMMIT")
            return released
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def status(self) -> dict[str, Any]:
        """Return active agents, active file claims, message count, and latest_seq."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            reaped = self._reap_stale_locked(conn, now)
            agent_rows = conn.execute(
                "SELECT handle, harness, role, session_id, pid, status, last_seen_at, created_at FROM agents ORDER BY created_at ASC"
            ).fetchall()
            claim_rows = conn.execute(
                "SELECT path, owner_handle, reason, claimed_at, expires_at FROM file_claims ORDER BY path ASC"
            ).fetchall()
            stats_row = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(MAX(seq), 0) AS latest FROM messages"
            ).fetchone()
            conn.execute("COMMIT")

            return {
                "db_path": str(self.db_path),
                "message_count": int(stats_row["total"]),
                "latest_seq": int(stats_row["latest"]),
                "reaped_stale_agents": reaped,
                "agents": [
                    {
                        "handle": r["handle"],
                        "harness": r["harness"],
                        "role": r["role"],
                        "session_id": r["session_id"],
                        "pid": int(r["pid"]),
                        "status": r["status"],
                        "last_seen_sec_ago": max(0, int(now - float(r["last_seen_at"]))),
                    }
                    for r in agent_rows
                ],
                "file_claims": [
                    {
                        "path": r["path"],
                        "owner": r["owner_handle"],
                        "reason": r["reason"],
                        "expires_in_sec": max(0, int(float(r["expires_at"]) - now)),
                    }
                    for r in claim_rows
                ],
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def clear(self) -> dict[str, int]:
        """Clear all messages and file claims (keeps active agents registered)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            claim_count = conn.execute("SELECT COUNT(*) FROM file_claims").fetchone()[0]
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM file_claims")
            conn.execute("COMMIT")
            return {"deleted_messages": int(msg_count), "deleted_claims": int(claim_count)}
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
