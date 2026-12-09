"""`POST /api/runs/{id}/cancel` (ADR-0030): a request, not a kill.

Offline by rule: TestClient runs the app in-process and the model is a fake, so
the only real moving part is the thread the turn runs on.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
import yaml

from rigging.events import EventLog
from rigging.manifest import load_manifest
from rigging.registry import Registry
from rigging.testing import FakeClient

fastapi = pytest.importorskip("fastapi", reason="needs the [service] extra")

from fastapi.testclient import TestClient  # noqa: E402  (after importorskip)

from rigging.service import ChatRunner, create_app  # noqa: E402

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _spec(tmp_path, **extra):
    data = {"name": "web-agent", "model": "fake", "system_prompt": "be terse",
            "limits": {"max_steps": 4}, "tools": ["refund", "echo"],
            "approval": {"policy": "cli", "side_effecting_tools": ["refund"]}}
    data.update(extra)
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    return load_manifest(str(path))


def _registry() -> Registry:
    reg = Registry()

    def refund(amount: int) -> str:
        """Refund money."""
        return f"refunded {amount}"

    def echo(text: str) -> str:
        """Echo text."""
        return text

    refund.__rigging_tool__ = {"name": "refund", "description": "Refund money.",
                               "side_effecting": True}
    echo.__rigging_tool__ = {"name": "echo", "description": "Echo text.",
                             "side_effecting": False}
    reg.add("tool", "refund", refund)
    reg.add("tool", "echo", echo)
    return reg


def _app(tmp_path, client: Any, *, spec=None, **kwargs):
    db = tmp_path / "web.db"
    EventLog(db).close()
    runner = ChatRunner(spec or _spec(tmp_path), str(db),
                        client_factory=lambda: client, registry=_registry())
    return TestClient(create_app(db, tokens=TOKEN, runner=runner, **kwargs)), db


def _wait(client: TestClient, run_id: str, type_: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/runs/{run_id}", headers=AUTH).json()
        for ev in body["events"]:
            if ev["type"] == type_:
                return ev
        time.sleep(0.05)
    raise AssertionError(f"{type_} never appeared for {run_id}")


class _Slow(FakeClient):
    """Blocks the first model call until the test says go."""

    def __init__(self, responses: list[Any], gate: threading.Event) -> None:
        super().__init__(responses)
        self._gate = gate

    def complete(self, request: Any) -> Any:
        self._gate.wait(10)
        return super().complete(request)


def test_unknown_and_finished_runs_cannot_be_cancelled(tmp_path):
    api, db = _app(tmp_path, FakeClient([]))

    assert api.post("/api/runs/r_missing/cancel", headers=AUTH).status_code == 404

    with EventLog(db) as log:
        run_id = log.start_run()
        log.finish_run(run_id, "ok")
    refused = api.post(f"/api/runs/{run_id}/cancel", headers=AUTH)
    assert refused.status_code == 409
    assert "nothing to stop" in refused.json()["detail"]


def test_cancel_stops_a_turn_before_its_tool_runs(tmp_path):
    gate = threading.Event()
    client = _Slow([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "echo", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "never reached"},
    ], gate)
    api, _ = _app(tmp_path, client)

    run_id = api.post("/api/chat", json={"prompt": "hi"}, headers=AUTH).json()["run_id"]
    _wait(api, run_id, "model_request")

    accepted = api.post(f"/api/runs/{run_id}/cancel", json={"reason": "test"}, headers=AUTH)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json() == {"run_id": run_id, "status": "cancelling"}
    # Asking twice while it is still running is not an error.
    assert api.post(f"/api/runs/{run_id}/cancel", headers=AUTH).status_code == 202

    gate.set()
    _wait(api, run_id, "run_finished")
    body = api.get(f"/api/runs/{run_id}", headers=AUTH).json()
    kinds = [e["type"] for e in body["events"]]

    assert body["run"]["status"] == "cancelled"
    assert "cancel_requested" in kinds
    assert "tool_result" not in kinds
    assert len(client.requests) == 1


def test_cancel_beats_an_approval_answered_later(tmp_path):
    """A parked run whose approval arrives after the stop stays stopped."""
    client = FakeClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "refund", "arguments": {"amount": 10}}]},
        {"role": "assistant", "content": "done"},
    ])
    spec = _spec(tmp_path, approval={"policy": "deferred",
                                     "side_effecting_tools": ["refund"]})
    api, _ = _app(tmp_path, client, spec=spec)

    run_id = api.post("/api/chat", json={"prompt": "refund 10"}, headers=AUTH).json()["run_id"]
    parked = _wait(api, run_id, "approval_pending")
    approval_id = parked["payload"]["approval_id"]

    assert api.post(f"/api/runs/{run_id}/cancel", headers=AUTH).status_code == 202

    answered = api.post(f"/api/approvals/{approval_id}",
                        json={"approve": True, "approver": "tester"}, headers=AUTH)
    assert answered.status_code == 200, answered.text
    assert answered.json()["status"] == "cancelled"

    events = api.get(f"/api/runs/{run_id}", headers=AUTH).json()["events"]
    kinds = [e["type"] for e in events]
    assert "tool_result" not in kinds
    assert "approval_verdict" not in kinds
    assert api.get(f"/api/runs/{run_id}", headers=AUTH).json()["run"]["status"] == "cancelled"
