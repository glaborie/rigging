"""Event-sourced run state (ADR-0005).

`run_events` is the source of truth. Messages, verdicts, usage and transcripts are
projections over it. One write path, so nothing can drift.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from rigging.redact import redact_event
from rigging.types import Message, ToolCall, Usage

EventType = Literal[
    "run_started",
    "input_received",
    "guardrail_verdict",
    "budget_check",
    "model_request",
    "model_response",
    "tool_call",
    "tool_batch",
    "approval_requested",
    "approval_pending",
    "approval_verdict",
    "run_resumed",
    "cancel_requested",
    "tool_result",
    "escalation",
    "output_verdict",
    "gateway_error",
    "sse_malformed",
    "error",
    "run_finished",
    "eval_verdict",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  created_at REAL NOT NULL,
  title      TEXT,
  spec_hash  TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  run_id        TEXT PRIMARY KEY,
  session_id    TEXT,
  started_at    REAL NOT NULL,
  finished_at   REAL,
  status        TEXT NOT NULL DEFAULT 'running',
  spec_hash     TEXT,
  model         TEXT,
  parent_run_id TEXT,
  FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE TABLE IF NOT EXISTS run_events (
  run_id        TEXT NOT NULL,
  seq           INTEGER NOT NULL,
  ts            REAL NOT NULL,
  type          TEXT NOT NULL,
  payload       TEXT NOT NULL,
  span_id       TEXT,
  parent_run_id TEXT,
  PRIMARY KEY (run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_type ON run_events(type);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
"""


def project_escalations(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """Handoffs as a human queue, newest first, joined to their run and session.

    Shared by `EventLog.escalations()` and the service's read-only
    `GET /api/escalations`: one projection, so the CLI and the page cannot drift.
    `rowid` breaks a `ts` tie so two escalations written in the same second keep
    their order.
    """
    limit = max(1, min(int(limit), 200))
    rows = conn.execute(
        "SELECT e.run_id, e.ts, e.payload, r.session_id, r.model, s.title"
        " FROM run_events e JOIN runs r ON r.run_id = e.run_id"
        " LEFT JOIN sessions s ON s.session_id = r.session_id"
        " WHERE e.type = 'escalation'"
        " ORDER BY e.ts DESC, e.rowid DESC LIMIT ?",
        (limit,),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(row["payload"])
        out.append({
            **payload,
            "run_id": row["run_id"],
            "session_id": row["session_id"],
            "session_title": row["title"],
            "model": row["model"],
            "ts": row["ts"],
        })
    return out


# A pending approval is an `approval_pending` event with no `approval_verdict`
# for the same `approval_id`, on a run whose status is still `pending_approval`
# (ADR-0029). Answered rows are excluded in SQL so the scan stays bounded by the
# queue, not the whole log, and the limit applies in the query.
_PENDING_APPROVALS = (
    "SELECT e.run_id, e.ts, e.payload, r.session_id, s.title"
    " FROM run_events e JOIN runs r ON r.run_id = e.run_id"
    " LEFT JOIN sessions s ON s.session_id = r.session_id"
    " WHERE e.type = 'approval_pending' AND r.status = 'pending_approval'"
    " AND NOT EXISTS (SELECT 1 FROM run_events v WHERE v.type = 'approval_verdict'"
    " AND json_extract(v.payload, '$.approval_id') = json_extract(e.payload, '$.approval_id'))"
)


def _approval_row(row: sqlite3.Row, now: float) -> dict[str, Any]:
    payload = json.loads(row["payload"])
    expires_at = payload.get("expires_at")
    return {
        **payload,
        "run_id": row["run_id"],
        "session_id": row["session_id"],
        "session_title": row["title"],
        "created_at": payload.get("created_at") or row["ts"],
        "age_s": max(0.0, now - float(payload.get("created_at") or row["ts"])),
        "expired": bool(expires_at is not None and now >= float(expires_at)),
    }


def project_approvals(conn: sqlite3.Connection, limit: int = 50,
                      *, now: float | None = None) -> list[dict[str, Any]]:
    """Approvals waiting for a human, newest first — a queue like escalations.

    Expired ones are listed, not hidden: a request nobody answered is exactly
    what an operator needs to see, and the TTL only decides at resume.
    """
    limit = max(1, min(int(limit), 200))
    now = time.time() if now is None else now
    rows = conn.execute(
        _PENDING_APPROVALS + " ORDER BY e.ts DESC, e.rowid DESC LIMIT ?", (limit,),
    )
    return [_approval_row(row, now) for row in rows]


def project_approval(conn: sqlite3.Connection, approval_id: str,
                     *, now: float | None = None) -> dict[str, Any] | None:
    """One pending approval by id, regardless of how long the queue is."""
    now = time.time() if now is None else now
    row = conn.execute(
        _PENDING_APPROVALS + " AND json_extract(e.payload, '$.approval_id') = ?"
        " ORDER BY e.ts DESC, e.rowid DESC LIMIT 1",
        (approval_id,),
    ).fetchone()
    return _approval_row(row, now) if row else None


class EventLog:
    """SQLite-backed append-only log. Every payload passes `redact_event`."""
    def __init__(self, path: str | Path = "rigging.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path))
        # A run started from the web view writes while the page reads. SQLite's
        # default is to fail a locked writer immediately; wait instead.
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()
        self._seq: dict[str, int] = {}

    # ------------------------------------------------------------------ writes

    def start_session(self, session_id: str | None = None, *, title: str = "", spec_hash: str = "") -> str:
        session_id = session_id or f"s_{uuid.uuid4().hex[:12]}"
        self._db.execute(
            "INSERT OR IGNORE INTO sessions(session_id, created_at, title, spec_hash) VALUES (?,?,?,?)",
            (session_id, time.time(), title, spec_hash),
        )
        self._db.commit()
        return session_id

    def start_run(self, *, session_id: str | None = None, spec_hash: str = "", model: str = "",
                  parent_run_id: str | None = None, run_id: str | None = None) -> str:
        """Open a run, or confirm one the caller already named.

        The web view names the run before starting its thread so the page can
        subscribe to the stream without racing the first event. Passing an
        existing id is therefore idempotent: the row and `run_started` are
        written once.
        """
        run_id = run_id or f"r_{uuid.uuid4().hex[:12]}"
        inserted = self._db.execute(
            "INSERT OR IGNORE INTO runs(run_id, session_id, started_at, status, spec_hash,"
            " model, parent_run_id) VALUES (?,?,?,?,?,?,?)",
            (run_id, session_id, time.time(), "running", spec_hash, model, parent_run_id),
        ).rowcount
        self._db.commit()
        if inserted:
            self.append(run_id, "run_started", {"model": model, "spec_hash": spec_hash})
        return run_id

    def claim_run(self, *, session_id: str, spec_hash: str = "", model: str = "",
                  run_id: str | None = None) -> str | None:
        """Open a root run only if its session has no other running root run.

        The check and insert share one `BEGIN IMMEDIATE` transaction, so two
        concurrent turns of one session cannot both claim it; the second gets
        `None`. Naming an existing id is idempotent, like `start_run`.
        """
        run_id = run_id or f"r_{uuid.uuid4().hex[:12]}"
        self._db.execute("BEGIN IMMEDIATE")
        try:
            existing = self._db.execute(
                "SELECT 1 FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if existing is not None:
                self._db.execute("ROLLBACK")
                return run_id
            busy = self._db.execute(
                "SELECT 1 FROM runs WHERE session_id=? AND status='running'"
                " AND parent_run_id IS NULL LIMIT 1",
                (session_id,),
            ).fetchone()
            if busy is not None:
                self._db.execute("ROLLBACK")
                return None
            self._db.execute(
                "INSERT INTO runs(run_id, session_id, started_at, status, spec_hash,"
                " model, parent_run_id) VALUES (?,?,?,?,?,?,?)",
                (run_id, session_id, time.time(), "running", spec_hash, model, None),
            )
            self._insert(run_id, "run_started", {"model": model, "spec_hash": spec_hash})
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return run_id

    def append(self, run_id: str, type_: EventType | str, payload: dict[str, Any],
               *, span_id: str | None = None, parent_run_id: str | None = None) -> int:
        seq = self._insert(run_id, type_, payload, span_id=span_id,
                           parent_run_id=parent_run_id)
        self._db.commit()
        return seq

    def _max_seq(self, run_id: str) -> int:
        row = self._db.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM run_events WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row[0])

    def _insert(self, run_id: str, type_: str, payload: dict[str, Any],
                *, span_id: str | None = None, parent_run_id: str | None = None) -> int:
        """Append without committing, so a caller can hold one transaction.

        The in-memory cursor is per instance, and a run can be written by more
        than one: the web view names a run, then its worker thread opens its own
        log, and a cancel POST writes through a third. Deriving the next seq from
        the log on every retry is what keeps two writers from colliding — the
        cache only saves the query when nobody else has appended in between.
        """
        for attempt in range(3):
            seq = (self._seq.get(run_id, 0) or self._max_seq(run_id)) + 1
            try:
                self._db.execute(
                    "INSERT INTO run_events(run_id, seq, ts, type, payload, span_id,"
                    " parent_run_id) VALUES (?,?,?,?,?,?,?)",
                    (run_id, seq, time.time(), type_,
                     json.dumps(redact_event(payload), default=str), span_id, parent_run_id),
                )
            except sqlite3.IntegrityError:
                # Someone else took this seq between our cache and the insert.
                if attempt == 2:
                    raise
                self._seq.pop(run_id, None)
                continue
            self._seq[run_id] = seq
            return seq
        raise AssertionError("unreachable")

    def finish_run(self, run_id: str, status: str) -> None:
        self._db.execute("UPDATE runs SET finished_at=?, status=? WHERE run_id=?",
                         (time.time(), status, run_id))
        self._db.commit()

    def request_cancel(self, run_id: str, *, reason: str = "", by: str = "") -> bool:
        """Record a stop request once, for a run that has not ended (ADR-0030).

        Idempotent by design: two clicks write one event, and the second is
        accepted rather than reported as an error — asking twice to stop
        something still running has one sensible answer. A terminal run returns
        `False`: the log cannot cancel the past.
        """
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute("SELECT status FROM runs WHERE run_id=?",
                                   (run_id,)).fetchone()
            if row is None or row["status"] not in ("running", "pending_approval"):
                self._db.execute("ROLLBACK")
                return False
            if self.cancel_event(run_id) is not None:
                self._db.execute("ROLLBACK")
                return True
            self._insert(run_id, "cancel_requested", {"reason": reason, "by": by})
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return True

    def cancel_requested(self, run_id: str) -> bool:
        """True once anyone asked this run to stop (ADR-0030)."""
        return self.cancel_event(run_id) is not None

    def cancel_event(self, run_id: str) -> dict[str, Any] | None:
        """The payload of the single stop request for a run, if there is one."""
        row = self._db.execute(
            "SELECT payload FROM run_events WHERE run_id=? AND type='cancel_requested'"
            " LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    # ------------------------------------------------------------------ reads

    def events(self, run_id: str, *, type_: str | None = None) -> Iterator[dict[str, Any]]:
        sql = "SELECT * FROM run_events WHERE run_id=? {}".format("AND type=?" if type_ else "")
        args = (run_id, type_) if type_ else (run_id,)
        for row in self._db.execute(sql + " ORDER BY seq", args):
            yield {
                "seq": row["seq"], "ts": row["ts"], "type": row["type"],
                "payload": json.loads(row["payload"]), "span_id": row["span_id"],
            }

    def messages(self, run_id: str) -> list[Message]:
        """Projection: the conversation as the model saw it."""
        out: list[Message] = []
        for ev in self.events(run_id):
            if ev["type"] == "input_received":
                out.append(Message(role="user", content=ev["payload"].get("content", "")))
            elif ev["type"] == "model_response":
                p = ev["payload"]
                out.append(Message(
                    role="assistant",
                    content=p.get("content", ""),
                    reasoning=p.get("reasoning"),
                    tool_calls=[ToolCall(**c) for c in p.get("tool_calls", [])],
                ))
            elif ev["type"] == "tool_result":
                p = ev["payload"]
                out.append(Message(role="tool", name=p.get("name"),
                                   tool_call_id=p.get("call_id"), content=p.get("content", ""),
                                   is_error=p.get("is_error", False)))
        return out

    def session_messages(self, session_id: str) -> list[Message]:
        """Projection: the session's conversation across its root runs, in order.

        Child runs (subagents) share the session id but are not the user's
        conversation, so they are excluded. Used by the web view to rebuild
        multi-turn history from the log instead of a server-side dict.
        """
        out: list[Message] = []
        rows = self._db.execute(
            "SELECT run_id FROM runs WHERE session_id=? AND parent_run_id IS NULL"
            " ORDER BY started_at, run_id",
            (session_id,),
        )
        for row in rows:
            out.extend(self.messages(row["run_id"]))
        return out

    def usage(self, run_id: str) -> Usage:
        total = Usage()
        for ev in self.events(run_id, type_="model_response"):
            u = ev["payload"].get("usage") or {}
            total = total + Usage(**u)
        return total

    def escalations(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Projection: structured handoffs, newest first — the human's queue."""
        return project_escalations(self._db, limit)

    def approvals(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Projection: side-effecting calls waiting for a human (ADR-0029)."""
        return project_approvals(self._db, limit)

    def find_approval(self, approval_id: str) -> dict[str, Any] | None:
        """Projection: one waiting approval by id, even past the list limit."""
        return project_approval(self._db, approval_id)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def pending_approval(self, run_id: str) -> dict[str, Any] | None:
        """The unanswered `approval_pending` for a run, if there is one."""
        answered = {
            ev["payload"].get("approval_id")
            for ev in self.events(run_id, type_="approval_verdict")
        }
        latest: dict[str, Any] | None = None
        for ev in self.events(run_id, type_="approval_pending"):
            if ev["payload"].get("approval_id") not in answered:
                latest = {**ev["payload"], "seq": ev["seq"], "ts": ev["ts"]}
        return latest

    def decide_approval(self, run_id: str, approval_id: str, *, approved: bool,
                        approver: str, note: str = "", tool: str = "") -> int | None:
        """Append `approval_verdict` exactly once, under a write lock (ADR-0029).

        Two clients answering the same approval must not both win: the check and
        the insert share one `BEGIN IMMEDIATE` transaction, so the second returns
        `None` and the caller reports a conflict instead of executing the tool.
        """
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for row in self._db.execute(
                "SELECT payload FROM run_events WHERE run_id=? AND type='approval_verdict'",
                (run_id,),
            ):
                if json.loads(row["payload"]).get("approval_id") == approval_id:
                    self._db.execute("ROLLBACK")
                    return None
            payload = {
                "approval_id": approval_id,
                "approved": approved,
                "approver": approver,
                "note": note,
            }
            if tool:
                # Same field the blocking path writes, so a verdict reads the same
                # whichever channel answered it.
                payload["tool"] = tool
            seq = self._insert(run_id, "approval_verdict", payload)
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return seq

    def export_jsonl(self, run_id: str, path: str | Path | None = None) -> Path:
        """The replayable transcript. `--replay` consumes exactly this file."""
        path = Path(path or f"runs/{run_id}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            row = self._db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            fh.write(json.dumps({"type": "run", "run": dict(row) if row else {}}) + "\n")
            for ev in self.events(run_id):
                fh.write(json.dumps(ev, default=str) + "\n")
        return path

    def runs(self, *, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs {} ORDER BY started_at DESC LIMIT ?".format(
            "WHERE session_id=?" if session_id else "")
        args = (session_id, limit) if session_id else (limit,)
        return [dict(r) for r in self._db.execute(sql, args)]

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> EventLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
