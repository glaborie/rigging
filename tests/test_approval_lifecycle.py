"""ADR-0029: an approval that outlives the run, and the invariant that comes first.

The one test that matters: **no side effect before approval.** Everything else in
this file exists to keep that sentence true after a resume, a denial, an expiry,
a second answer, or an edited log.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from rigging.config import settings
from rigging.errors import RiggingError
from rigging.events import EventLog
from rigging.loop import resume_run, run_agent
from rigging.manifest import AgentSpec, ApprovalCfg, Limits
from rigging.registry import Registry
from rigging.testing import FakeClient
from rigging.types import Message, ModelResponse, RunResult, ToolCall, Usage


def _resp(content: str = "", calls: list[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=content, tool_calls=calls or []),
        usage=Usage(input_tokens=10, output_tokens=5), finish_reason="stop", model="fake",
    )


def _refund(amount: int = 10, call_id: str = "c1") -> ModelResponse:
    return _resp(calls=[ToolCall(id=call_id, name="refund", arguments={"amount": amount})])


def _registry(counts: dict[str, int]) -> Registry:
    """Tools whose side effects are counted, so "did it run" is a number."""
    reg = Registry()

    def echo(text: str) -> str:
        """Echo text."""
        counts["echo"] = counts.get("echo", 0) + 1
        return text

    def refund(amount: int) -> str:
        """Refund money."""
        counts["refund"] = counts.get("refund", 0) + 1
        return f"refunded {amount}"

    for fn, name, side in ((echo, "echo", False), (refund, "refund", True)):
        fn.__rigging_tool__ = {"name": name, "description": fn.__doc__,  # type: ignore[attr-defined]
                               "side_effecting": side}
        reg.add("tool", name, fn)
    return reg


def _spec(**kw: Any) -> AgentSpec:
    base: dict[str, Any] = dict(
        name="t", model="fake", tools=["refund"],
        approval=ApprovalCfg(policy="deferred"), limits=Limits(max_steps=4),
    )
    base.update(kw)
    return AgentSpec(**base)


def _events(log: EventLog, run_id: str) -> list[str]:
    return [ev["type"] for ev in log.events(run_id)]


# ------------------------------------------------------------------ suspension

def test_a_deferred_approval_stops_before_the_tool_runs(tmp_path: Path) -> None:
    """The invariant, first: nothing executed, one question recorded."""
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("done")])
    with EventLog(tmp_path / "r.db") as log:
        result = run_agent(_spec(), "refund 10", registry=_registry(counts),
                           client=client, log=log)
        types = _events(log, result.run_id)
        row = log.get_run(result.run_id)

    assert result.status == "pending_approval"
    assert counts == {}                     # the whole point: no side effect
    assert result.pending is not None
    assert result.pending.tool == "refund"
    assert result.pending.arguments == {"amount": 10}
    assert result.pending.approval_id.startswith("ap_")
    assert "approval_pending" in types
    assert "tool_result" not in types
    assert len(client.requests) == 1        # the model was not asked again
    assert row is not None and row["status"] == "pending_approval"
    assert row["finished_at"] is not None   # the run ended, it did not hang


def test_the_pending_approval_is_listed_until_it_is_answered(tmp_path: Path) -> None:
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("done")])
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(_spec(), "refund 10", registry=_registry(counts),
                          client=client, log=log)
        waiting = log.approvals()
        pending = first.pending
        assert pending is not None
        resume_run(_spec(), first.run_id, approved=True, approver="alice",
                   registry=_registry(counts), client=client, log=log)
        after = log.approvals()

    assert [row["approval_id"] for row in waiting] == [pending.approval_id]
    assert waiting[0]["run_id"] == first.run_id
    assert waiting[0]["expired"] is False
    assert after == []                      # answered questions leave the queue


# ------------------------------------------------------------------ resume

def test_approving_runs_the_tool_exactly_once(tmp_path: Path) -> None:
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("done")])
    reg = _registry(counts)
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(_spec(), "refund 10", registry=reg, client=client, log=log)
        second = resume_run(_spec(), first.run_id, approved=True, approver="alice",
                            registry=reg, client=client, log=log)
        types = _events(log, first.run_id)
        results = list(log.events(first.run_id, type_="tool_result"))
        resumed = list(log.events(first.run_id, type_="run_resumed"))

    assert second.status == "ok"
    assert second.output == "done"
    assert counts["refund"] == 1            # once, not twice
    assert len(results) == 1
    assert results[0]["payload"]["content"] == "refunded 10"
    assert "run_resumed" in types
    assert resumed[0]["payload"]["approver"] == "alice"
    assert resumed[0]["payload"]["approved"] is True
    assert len(client.requests) == 2


def test_resume_continues_the_transcript_instead_of_replaying_it(tmp_path: Path) -> None:
    """A tool that already ran is in the log; the resumed run must not run it again."""
    counts: dict[str, int] = {}
    two_calls = _resp(calls=[
        ToolCall(id="a", name="echo", arguments={"text": "hi"}),
        ToolCall(id="b", name="refund", arguments={"amount": 10}),
    ])
    client = FakeClient([two_calls, _resp("done")])
    reg = _registry(counts)
    with EventLog(tmp_path / "r.db") as log:
        spec = _spec(tools=["echo", "refund"], system_prompt="be brief")
        first = run_agent(spec, "go", registry=reg, client=client, log=log)
        second = resume_run(spec, first.run_id, approved=True, approver="alice",
                            registry=reg, client=client, log=log)
        results = [ev["payload"]["name"]
                   for ev in log.events(first.run_id, type_="tool_result")]

    assert second.status == "ok"
    assert counts["echo"] == 1              # the sibling call was not replayed
    assert counts["refund"] == 1
    assert results == ["echo", "refund"]    # declared order, one result each

    history = client.requests[1].messages
    assert [m.role for m in history] == ["system", "user", "assistant", "tool", "tool"]
    assert sum(1 for m in history if m.role == "user") == 1   # no second prompt
    assert sum(1 for m in history if m.role == "system") == 1


def test_a_deferred_pii_argument_can_be_approved_and_resumed(tmp_path: Path) -> None:
    """Regression #28: the digest is over the redacted arguments stored in the log."""
    seen: list[dict[str, Any]] = []
    reg = Registry()

    def notify_customer(contact: str, message: str) -> str:
        """Notify a customer."""
        seen.append({"contact": contact, "message": message})
        return "sent"

    notify_customer.__rigging_tool__ = {  # type: ignore[attr-defined]
        "name": "notify_customer", "description": "Notify.", "side_effecting": True,
    }
    reg.add("tool", "notify_customer", notify_customer)
    client = FakeClient([
        _resp(calls=[ToolCall(id="c1", name="notify_customer",
                              arguments={"contact": "anna@example.com",
                                         "message": "shipped"})]),
        _resp("done"),
    ])
    spec = _spec(tools=["notify_customer"])
    db = tmp_path / "r.db"
    with EventLog(db) as log:
        first = run_agent(spec, "notify", registry=reg, client=client, log=log)
        assert first.status == "pending_approval"
        second = resume_run(spec, first.run_id, approved=True, approver="alice",
                            registry=reg, client=client, log=log)

    assert second.status == "ok"
    assert first.pending is not None
    assert first.pending.arguments == {"contact": "[REDACTED]", "message": "shipped"}
    assert seen == [{"contact": "[REDACTED]", "message": "shipped"}]
    assert b"anna@example.com" not in db.read_bytes()


def test_denying_resumes_with_a_denial_and_no_side_effect(tmp_path: Path) -> None:
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("understood")])
    reg = _registry(counts)
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(_spec(), "refund 10", registry=reg, client=client, log=log)
        second = resume_run(_spec(), first.run_id, approved=False, approver="bob",
                            note="out of policy", registry=reg, client=client, log=log)
        verdicts = list(log.events(first.run_id, type_="approval_verdict"))

    assert second.status == "ok"
    assert counts == {}
    assert any("denied by approval policy: out of policy" in (m.content or "")
               for m in client.requests[1].messages if m.role == "tool")
    assert verdicts[-1]["payload"]["approver"] == "bob"
    assert verdicts[-1]["payload"]["approved"] is False


# ------------------------------------------------------------------ refusals

def test_one_approval_gets_one_verdict(tmp_path: Path) -> None:
    """Two clients racing must not produce two refunds (ADR-0029)."""
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("done")])
    reg = _registry(counts)
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(_spec(), "refund 10", registry=reg, client=client, log=log)
        pending = first.pending
        assert pending is not None
        resume_run(_spec(), first.run_id, approved=True, approver="a",
                   registry=reg, client=client, log=log)

        # the transaction guard itself: the second answer loses, and writes nothing
        assert log.decide_approval(first.run_id, pending.approval_id, approved=True,
                                   approver="b") is None
        with pytest.raises(RiggingError, match="not 'pending_approval'"):
            resume_run(_spec(), first.run_id, approved=True, approver="b",
                       registry=reg, client=client, log=log)
        verdicts = list(log.events(first.run_id, type_="approval_verdict"))

    assert len(verdicts) == 1
    assert counts["refund"] == 1


def test_resuming_a_finished_run_is_refused(tmp_path: Path) -> None:
    counts: dict[str, int] = {}
    client = FakeClient([_resp("no tools at all")])
    with EventLog(tmp_path / "r.db") as log:
        result = run_agent(_spec(), "hi", registry=_registry(counts), client=client, log=log)
        with pytest.raises(RiggingError, match="not 'pending_approval'"):
            resume_run(_spec(), result.run_id, approved=True, approver="a",
                       registry=_registry(counts), client=client, log=log)


def test_an_expired_approval_denies_even_when_approved(tmp_path: Path,
                                                       monkeypatch: Any) -> None:
    """Silence is a denial: a stale yes must not authorise anything (ADR-0023/0029)."""
    monkeypatch.setattr(settings, "approval_ttl_s", 0.0)
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("ok")])
    reg = _registry(counts)
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(_spec(), "refund 10", registry=reg, client=client, log=log)
        second = resume_run(_spec(), first.run_id, approved=True, approver="a",
                            registry=reg, client=client, log=log)
        verdict = list(log.events(first.run_id, type_="approval_verdict"))[-1]["payload"]

    assert counts == {}
    assert second.status == "ok"
    assert verdict["approved"] is False
    assert verdict["note"].startswith("expired")


def test_resuming_under_an_edited_manifest_is_refused(tmp_path: Path) -> None:
    """The approval is bound to the manifest that will enforce it (issue #27)."""
    counts: dict[str, int] = {}
    client = FakeClient([_refund(), _resp("done")])
    reg = _registry(counts)
    spec = _spec()
    spec.spec_hash = "abc123"               # what start_run recorded for the original
    edited = _spec()
    edited.spec_hash = "def456"
    with EventLog(tmp_path / "r.db") as log:
        first = run_agent(spec, "refund 10", registry=reg, client=client, log=log)
        with pytest.raises(RiggingError, match="refusing to resume under a different manifest"):
            resume_run(edited, first.run_id, approved=True, approver="alice",
                       registry=reg, client=client, log=log)
        assert log.get_run(first.run_id)["status"] == "pending_approval"  # type: ignore[index]
        second = resume_run(spec, first.run_id, approved=True, approver="alice",
                            registry=reg, client=client, log=log)

    assert second.status == "ok"
    assert counts["refund"] == 1


def test_an_edited_request_cannot_turn_into_another_approval(tmp_path: Path) -> None:
    """The approval is bound to the arguments it was issued against."""
    counts: dict[str, int] = {}
    client = FakeClient([_refund(10), _resp("done")])
    db = tmp_path / "r.db"
    with EventLog(db) as log:
        first = run_agent(_spec(), "refund 10", registry=_registry(counts),
                          client=client, log=log)

    conn = sqlite3.connect(db)
    row = conn.execute("SELECT payload FROM run_events WHERE run_id=? AND type='approval_pending'",
                       (first.run_id,)).fetchone()
    payload = json.loads(row[0])
    payload["arguments"]["amount"] = 10000      # somebody edits the ask
    conn.execute("UPDATE run_events SET payload=? WHERE run_id=? AND type='approval_pending'",
                 (json.dumps(payload), first.run_id))
    conn.commit()
    conn.close()

    with EventLog(db) as log, pytest.raises(RiggingError, match="no longer matches"):
        resume_run(_spec(), first.run_id, approved=True, approver="a",
                   registry=_registry(counts), client=client, log=log)
    assert counts == {}


# ------------------------------------------------------------------ large queue

def _seed_pending(log: EventLog, count: int) -> list[tuple[str, str]]:
    """Write ``count`` parked approvals directly; the loop is not under test."""
    out: list[tuple[str, str]] = []
    for i in range(count):
        run_id = log.start_run(model="fake")
        approval_id = f"ap_{i:04d}"
        log.append(run_id, "approval_pending", {
            "approval_id": approval_id, "call_id": f"c{i}", "tool": "refund",
            "arguments": {"amount": i}, "reason": "side effect",
        })
        log.finish_run(run_id, "pending_approval")
        out.append((approval_id, run_id))
    return out


def test_oldest_approval_beyond_200_is_found_and_the_list_stays_bounded(tmp_path: Path) -> None:
    with EventLog(tmp_path / "r.db") as log:
        seeded = _seed_pending(log, 201)
        oldest_id, oldest_run = seeded[0]
        listing = log.approvals(limit=200)
        found = log.find_approval(oldest_id)
        missing = log.find_approval("ap_nope")
        log.decide_approval(oldest_run, oldest_id, approved=True, approver="alice")
        after = log.find_approval(oldest_id)

    assert len(listing) == 200
    assert oldest_id not in {row["approval_id"] for row in listing}
    assert found is not None and found["run_id"] == oldest_run
    assert found["approval_id"] == oldest_id
    assert missing is None
    assert after is None


def test_cli_approve_answers_an_approval_older_than_the_newest_200(
    tmp_path: Path, monkeypatch: Any, capsys: Any,
) -> None:
    from rigging import cli

    db = tmp_path / "r.db"
    with EventLog(db) as log:
        oldest_id, oldest_run = _seed_pending(log, 201)[0]

    seen: dict[str, Any] = {}

    def fake_resume(spec: Any, run_id: str, **kw: Any) -> RunResult:
        seen.update(run_id=run_id, **kw)
        return RunResult(run_id=run_id, status="ok")

    monkeypatch.setattr(cli, "load_manifest", lambda *a, **k: _spec())
    monkeypatch.setattr("rigging.loop.resume_run", fake_resume)

    assert cli.main(["approve", "agent.yaml", oldest_id, "--db", str(db)]) == 0
    assert seen["run_id"] == oldest_run
    assert seen["approved"] is True
    assert "no pending approval" not in capsys.readouterr().err


def test_service_answer_deferred_answers_an_approval_older_than_the_newest_200(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    from rigging.service.chat import ChatRunner

    db = tmp_path / "r.db"
    with EventLog(db) as log:
        oldest_id, oldest_run = _seed_pending(log, 201)[0]

    seen: dict[str, Any] = {}

    def fake_resume(spec: Any, run_id: str, **kw: Any) -> RunResult:
        seen.update(run_id=run_id, **kw)
        return RunResult(run_id=run_id, status="ok")

    monkeypatch.setattr("rigging.loop.resume_run", fake_resume)
    runner = ChatRunner(_spec(), str(db), client_factory=lambda: FakeClient([]))
    result = runner.answer_deferred(oldest_id, approved=True, approver="alice")

    assert result.run_id == oldest_run
    assert seen["run_id"] == oldest_run
    assert seen["approved"] is True
