"""Cancellation (ADR-0030): a stop is a log event the loop honours between steps.

The property under test is narrow and worth stating: a stopped run executes no
side effect that had not already started, keeps what the model had already said,
and ends `cancelled` in the log even when nobody resumes it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rigging.approvals import DeferredApproval
from rigging.cancel import EventCancellation
from rigging.events import EventLog
from rigging.loop import resume_run, run_agent
from rigging.manifest import AgentSpec, Limits
from rigging.registry import Registry
from rigging.testing import FakeClient
from rigging.types import Message, ModelResponse, ToolCall, Usage


def _resp(content: str = "", calls: list[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=content, tool_calls=calls or []),
        usage=Usage(input_tokens=10, output_tokens=5), finish_reason="stop", model="fake",
    )


def _spec(**kw: Any) -> AgentSpec:
    base = dict(name="t", model="fake", tools=[], limits=Limits(max_steps=3))
    base.update(kw)
    return AgentSpec(**base)


def _registry(on_stop: EventCancellation | None = None) -> Registry:
    reg = Registry()

    def echo(text: str) -> str:
        """Echo text."""
        return text

    def stop_now() -> str:
        """Ask the harness to stop, then return."""
        if on_stop is not None:
            on_stop.set()
        return "stop requested"

    def refund(amount: int) -> str:
        """Refund money."""
        return f"refunded {amount}"

    for fn, name, side in ((echo, "echo", False), (stop_now, "stop_now", False),
                           (refund, "refund", True)):
        fn.__rigging_tool__ = {"name": name, "description": fn.__doc__,
                               "side_effecting": side}
        reg.add("tool", name, fn)
    return reg


class _CancelsDuringFirstCall(FakeClient):
    """Stops the run while the model is 'thinking', like a click on the page."""

    def __init__(self, responses: list[Any], on_first: Any) -> None:
        super().__init__(responses)
        self._on_first = on_first
        self._calls = 0

    def complete(self, request: Any) -> ModelResponse:
        self._calls += 1
        if self._calls == 1:
            self._on_first()
        return super().complete(request)


def test_a_stop_request_is_recorded_once_and_never_on_a_finished_run(tmp_path: Path) -> None:
    with EventLog(tmp_path / "r.db") as log:
        run_id = log.start_run()
        assert log.cancel_requested(run_id) is False

        assert log.request_cancel(run_id, reason="changed my mind", by="test") is True
        # Idempotent: the second ask is accepted, and writes nothing.
        assert log.request_cancel(run_id, reason="again") is True
        asked = [e for e in log.events(run_id) if e["type"] == "cancel_requested"]
        assert len(asked) == 1
        assert asked[0]["payload"]["reason"] == "changed my mind"

        log.finish_run(run_id, "ok")
        assert log.request_cancel(run_id) is False
        assert len([e for e in log.events(run_id) if e["type"] == "cancel_requested"]) == 1


def test_a_stop_during_the_model_call_prevents_the_side_effect(tmp_path: Path) -> None:
    stop = EventCancellation()
    client = _CancelsDuringFirstCall(
        [_resp(calls=[ToolCall(id="1", name="stop_now", arguments={})]), _resp("never reached")],
        on_first=stop.set,
    )
    with EventLog(tmp_path / "r.db") as log:
        result = run_agent(_spec(tools=["stop_now"]), "go", registry=_registry(),
                           client=client, log=log, cancel=stop)
        events = list(log.events(result.run_id))
        row = log.get_run(result.run_id)

    assert result.status == "cancelled"
    assert len(client.requests) == 1  # the second step never happened
    assert not [e for e in events if e["type"] == "tool_result"]
    assert [e for e in events if e["type"] == "run_finished"][-1]["payload"]["status"] == "cancelled"
    assert row is not None and row["status"] == "cancelled"


def test_a_stop_after_one_call_skips_the_rest_of_the_batch(tmp_path: Path) -> None:
    stop = EventCancellation()
    batch = [
        ToolCall(id="1", name="stop_now", arguments={}),
        ToolCall(id="2", name="echo", arguments={"text": "second"}),
    ]
    client = FakeClient([_resp(calls=batch), _resp("never reached")])
    with EventLog(tmp_path / "r.db") as log:
        result = run_agent(_spec(tools=["stop_now", "echo"]), "go",
                           registry=_registry(on_stop=stop), client=client, log=log,
                           cancel=stop)
        results = [e["payload"] for e in log.events(result.run_id) if e["type"] == "tool_result"]

    assert result.status == "cancelled"
    assert [r["name"] for r in results] == ["stop_now"]  # the second call never ran


def test_a_cancelled_run_keeps_what_the_model_already_said(tmp_path: Path) -> None:
    stop = EventCancellation()
    client = _CancelsDuringFirstCall(
        [_resp(content="half an answer", calls=[ToolCall(id="1", name="echo",
                                                         arguments={"text": "x"})])],
        on_first=stop.set,
    )
    with EventLog(tmp_path / "r.db") as log:
        result = run_agent(_spec(tools=["echo"]), "go", registry=_registry(),
                           client=client, log=log, cancel=stop)
    assert result.status == "cancelled"
    assert result.output == "half an answer"


def test_a_stop_while_parked_refuses_the_approval(tmp_path: Path) -> None:
    """The strongest guarantee: a withdrawn request cannot be answered later."""
    spec = _spec(tools=["refund"])
    client = FakeClient([
        _resp(calls=[ToolCall(id="1", name="refund", arguments={"amount": 5})]),
        _resp("done"),
    ])
    with EventLog(tmp_path / "r.db") as log:
        parked = run_agent(spec, "go", registry=_registry(), client=client, log=log,
                           approval=DeferredApproval())
        assert parked.status == "pending_approval"

        assert log.request_cancel(parked.run_id, reason="changed my mind") is True
        resumed = resume_run(spec, parked.run_id, approved=True, approver="test",
                             log=log, client=client)
        events = list(log.events(parked.run_id))
        row = log.get_run(parked.run_id)

    assert resumed.status == "cancelled"
    assert not [e for e in events if e["type"] == "approval_verdict"]
    assert not [e for e in events if e["type"] == "tool_result"]
    assert row is not None and row["status"] == "cancelled"
