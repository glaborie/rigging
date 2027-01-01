"""Exporters and eval: the observability contract, without a network."""

from __future__ import annotations

import base64
import json

import yaml

from rigging.events import EventLog
from rigging.loop import run_agent
from rigging.manifest import load_manifest
from rigging.testing import FakeClient


class RecordingExporter:
    name = "recording"

    def __init__(self) -> None:
        self.spans: list[tuple[str, dict]] = []
        self.ended: list[tuple[str, dict]] = []
        self.closed = False

    def start_span(self, name, attributes):
        self.spans.append((name, attributes))
        return {"name": name}

    def end_span(self, span, attributes=None):
        self.ended.append((span["name"], attributes or {}))

    def close(self):
        self.closed = True


def _spec(tmp_path, **extra):
    data = {"name": "t", "model": "test", "system_prompt": "be terse", "limits": {"max_steps": 4}}
    data.update(extra)
    p = tmp_path / "a.yaml"
    p.write_text(yaml.safe_dump(data))
    return load_manifest(str(p))


def _patched_exporters(monkeypatch, obj):
    import rigging.observability as obs

    monkeypatch.setitem(obs.EXPORTERS, "console", lambda **kw: obj)


def test_manifest_exporter_receives_run_model_and_tool_spans(tmp_path, monkeypatch):
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, tools=["sha256_hex"], observability={"exporters": ["console"]})

    result = run_agent(spec, "hash it", log=EventLog(tmp_path / "s.db"), client=FakeClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "done"},
    ]))

    names = [n for n, _ in exporter.spans]
    assert names == ["invoke_agent", "chat", "execute_tool", "chat"], names
    root_attrs = exporter.spans[0][1]
    assert root_attrs["gen_ai.request.model"] == "test"
    assert root_attrs["session.id"] and root_attrs["rigging.run_id"] == result.run_id
    tool_attrs = dict(exporter.spans)[ "execute_tool"]
    assert tool_attrs["gen_ai.tool.name"] == "sha256_hex"
    ended_root = exporter.ended[-1][1]  # the root span ends last
    assert ended_root["rigging.status"] == "ok" and ended_root["rigging.steps"] == 2
    assert exporter.closed is True


def test_spans_carry_the_prompt_and_answer(tmp_path, monkeypatch):
    """The UI's input/output columns come from langfuse.observation.*, not gen_ai.*."""
    import json

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hash it", log=EventLog(tmp_path / "c.db"),
              client=FakeClient([{"role": "assistant", "content": "done"}]))

    root = exporter.spans[0][1]
    assert json.loads(root["langfuse.observation.input"]) == "hash it"
    chat_input = json.loads(dict(exporter.spans)["chat"]["langfuse.observation.input"])
    assert {"role": "user", "content": "hash it"} in chat_input

    ended = dict(exporter.ended)
    assert json.loads(ended["invoke_agent"]["langfuse.observation.output"]) == "done"
    assert json.loads(ended["chat"]["langfuse.observation.output"]) == "done"


def test_trace_input_output_are_not_written(tmp_path, monkeypatch):
    """v4 has no trace-level input/output; the legacy pair is deliberately gone."""
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hash it", log=EventLog(tmp_path / "v4.db"),
              client=FakeClient([{"role": "assistant", "content": "done"}]))

    for _, attrs in exporter.spans + exporter.ended:
        assert "langfuse.trace.input" not in attrs
        assert "langfuse.trace.output" not in attrs


def test_every_span_gets_an_explicit_observation_type(tmp_path, monkeypatch):
    """A recognized type beats inference, and keeps the ATIF projection stable."""
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, tools=["sha256_hex"], observability={"exporters": ["console"]})

    run_agent(spec, "hash it", log=EventLog(tmp_path / "type.db"), client=FakeClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "done"},
    ]))

    types = dict(exporter.spans)
    assert types["invoke_agent"]["langfuse.observation.type"] == "agent"
    assert types["chat"]["langfuse.observation.type"] == "generation"
    assert types["execute_tool"]["langfuse.observation.type"] == "tool"


def test_tool_span_output_is_guardrailed_and_redacted(tmp_path, monkeypatch):
    """A tool result must not reach a trace before on_tool_result or redaction."""
    from rigging.guardrails.pii import PIIPseudonymiseGuardrail, PIIRedactionGuardrail
    from rigging.manifest import GuardrailRef, Guardrails
    from rigging.registry import Registry

    email = "joel@example.com"

    def lookup() -> str:
        """Look up a customer."""
        return f"customer {email}"

    lookup.__rigging_tool__ = {  # type: ignore[attr-defined]
        "name": "lookup", "description": "Lookup.", "side_effecting": False,
    }
    for name, cls, guardrail, expected in (
        ("pseudonymise", PIIPseudonymiseGuardrail, "pii_pseudonymise",
         "customer [EMAIL_1]"),
        ("redact", PIIRedactionGuardrail, "pii_redaction", "customer [REDACTED]"),
    ):
        registry = Registry()
        registry.add("guardrail", guardrail, cls)
        registry.add("tool", "lookup", lookup)
        exporter = RecordingExporter()
        _patched_exporters(monkeypatch, exporter)
        spec = _spec(tmp_path, tools=["lookup"], observability={"exporters": ["console"]})
        spec.guardrails = Guardrails(
            on_input=[GuardrailRef(name=guardrail)],
            on_tool_result=([GuardrailRef(name=guardrail)]
                            if guardrail == "pii_pseudonymise" else []),
        )
        run_agent(spec, "email me", log=EventLog(tmp_path / f"{name}.db"),
                  registry=registry, client=FakeClient([
                      {"role": "assistant", "content": "", "tool_calls": [
                          {"id": "1", "name": "lookup", "arguments": {}}]},
                      {"role": "assistant", "content": "done"},
                  ]))
        ended = dict(exporter.ended)
        assert json.loads(ended["execute_tool"]["langfuse.observation.output"]) == expected
        tool_spans = [attrs for name, attrs in exporter.spans + exporter.ended
                      if name == "execute_tool"]
        assert all(email not in json.dumps(attrs) for attrs in tool_spans)


def test_capture_content_false_keeps_content_out_of_spans(tmp_path, monkeypatch):
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, observability={"exporters": ["console"], "capture_content": False})

    run_agent(spec, "secret", log=EventLog(tmp_path / "d.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    for _, attrs in exporter.spans + exporter.ended:
        assert "langfuse.observation.input" not in attrs
        assert "langfuse.observation.output" not in attrs
    for _, attrs in exporter.spans:
        # Type is metadata, not content: it survives capture_content: false so the
        # ATIF projection and v4 observation filters still work.
        assert "langfuse.observation.type" in attrs


def test_exporter_capture_content_false_drops_content(monkeypatch):
    from rigging.observability import LangfuseExporter

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    exporter = LangfuseExporter(capture_content=False)
    assert exporter._attributes({
        "langfuse.observation.input": '"x"',
        "gen_ai.request.model": "m",
    }) == {"gen_ai.request.model": "m"}


def test_no_spans_without_the_manifest_asking(tmp_path, monkeypatch):
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path)
    run_agent(spec, "hi", log=EventLog(tmp_path / "n.db"),
              client=FakeClient([{"role": "assistant", "content": "hello"}]))
    assert exporter.spans == [] and exporter.closed is False


def test_a_broken_exporter_never_breaks_a_run(tmp_path, monkeypatch):
    class Broken:
        name = "broken"

        def start_span(self, name, attributes):
            raise RuntimeError("boom")

        def end_span(self, span, attributes=None):
            raise RuntimeError("boom")

        def close(self):
            raise RuntimeError("boom")

    _patched_exporters(monkeypatch, Broken())
    spec = _spec(tmp_path, observability={"exporters": ["console"]})
    result = run_agent(spec, "hi", log=EventLog(tmp_path / "b.db"),
                       client=FakeClient([{"role": "assistant", "content": "hello"}]))
    assert result.status == "ok" and result.output == "hello"


# ------------------------------------------------- exporters close on every exit

def test_exporters_close_when_the_output_is_denied(tmp_path, monkeypatch):
    """A denied run still produced spans; dropping the batch would lose them."""
    from rigging.manifest import GuardrailRef, Guardrails
    from rigging.protocols import Allow, Deny
    from rigging.registry import Registry

    class NoApologies:
        name = "no_apologies"
        hooks = ("on_output",)

        def on_input(self, messages): return Allow()
        def on_tool_call(self, call, tool): return Allow()
        def on_tool_result(self, call, content): return Allow()
        def on_output(self, text, messages): return Deny("no")

    reg = Registry()
    reg.add("guardrail", "no_apologies", NoApologies())
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, observability={"exporters": ["console"]})
    spec.guardrails = Guardrails(on_output=[GuardrailRef(name="no_apologies")])

    result = run_agent(spec, "hi", log=EventLog(tmp_path / "d.db"), registry=reg,
                       client=FakeClient([{"role": "assistant", "content": "sorry"}]))

    assert result.status == "denied"
    assert exporter.closed is True
    # The root span must be *ended*, not just flushed: a run-level backend would
    # otherwise leave the run RUNNING forever.
    assert exporter.ended[-1][0] == "invoke_agent"
    assert exporter.ended[-1][1]["rigging.status"] == "denied"


def test_exporters_close_when_the_budget_is_exhausted(tmp_path, monkeypatch):
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, tools=["sha256_hex"], limits={"max_steps": 1},
                 observability={"exporters": ["console"]})

    # One tool call uses the only step; the final-answer call has no scripted
    # response left, so the run ends as budget_exhausted.
    result = run_agent(spec, "hash", log=EventLog(tmp_path / "b.db"), client=FakeClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
    ]))

    assert result.status == "budget_exhausted"
    assert exporter.closed is True
    assert exporter.ended[-1][0] == "invoke_agent"
    assert exporter.ended[-1][1]["rigging.status"] == "budget_exhausted"

def test_eval_predicates_over_the_event_log(tmp_path, monkeypatch):
    import rigging.eval as eval_mod

    manifest = tmp_path / "agent.yaml"
    manifest.write_text(yaml.safe_dump({
        "name": "e", "model": "test", "system_prompt": "be terse",
        "tools": ["sha256_hex"], "limits": {"max_steps": 4},
    }))
    suite = tmp_path / "suite.yaml"
    suite.write_text(yaml.safe_dump({
        "name": "t", "manifest": "agent.yaml", "approval": "deny",
        "cases": [
            {"id": "calls-tool", "prompt": "hash x",
             "expect": {"status": "ok", "tools_called": ["sha256_hex"],
                        "must_include": ["digest"]}},
            {"id": "wrong-tool", "prompt": "hash x",
             "expect": {"tools_called": ["refund_order"]}},  # must fail
        ],
    }))

    script = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "The digest is computed."},
    ]
    real_run = eval_mod.run_agent

    def fake_run(spec, prompt, **kw):
        kw["client"] = FakeClient(list(script))
        return real_run(spec, prompt, **kw)

    monkeypatch.setattr(eval_mod, "run_agent", fake_run)
    results, _ = eval_mod.run_suite(suite, db=tmp_path / "ev.db")
    by_id = {r.id: r for r in results}
    assert by_id["calls-tool"].passed, by_id["calls-tool"].failures
    assert not by_id["wrong-tool"].passed
    assert "was not called" in by_id["wrong-tool"].failures[0]


# ------------------------------------------------------------------ langfuse host

def test_langfuse_host_is_honoured(monkeypatch):
    from rigging.observability import LangfuseExporter

    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    exporter = LangfuseExporter()
    assert exporter.endpoint == "https://cloud.langfuse.com/api/public/otel/v1/traces"


def test_langfuse_host_wins_over_the_legacy_base_url(monkeypatch):
    from rigging.observability import LangfuseExporter

    monkeypatch.setenv("LANGFUSE_HOST", "https://host.example")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://legacy.example")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    assert LangfuseExporter().endpoint == "https://host.example/api/public/otel/v1/traces"


def test_langfuse_legacy_base_url_still_works(monkeypatch):
    import rigging.observability as obs

    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://legacy.example/")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setattr(obs, "settings", _no_dotenv())  # no LANGFUSE_HOST in .env
    assert obs.LangfuseExporter().endpoint == "https://legacy.example/api/public/otel/v1/traces"


class _no_dotenv:
    """Stand-in for Settings with no .env keys, so a test sees the environment only."""

    langfuse_host = ""
    langfuse_public_key = ""
    langfuse_secret_key = ""


def test_langfuse_credentials_are_required(monkeypatch):
    import pytest

    import rigging.observability as obs

    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.setattr(obs, "settings", _no_dotenv())
    with pytest.raises(ValueError, match="LANGFUSE_PUBLIC_KEY"):
        obs.LangfuseExporter()


def test_settings_reads_langfuse_keys_from_the_env_file(tmp_path, monkeypatch):
    """.env is the documented home for secrets; `harness run` must not need sourcing."""
    from rigging.config import Settings

    for key in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "LANGFUSE_HOST=https://cloud.langfuse.com\n"
        "LANGFUSE_PUBLIC_KEY=pk-from-file\n"
        "LANGFUSE_SECRET_KEY=sk-from-file\n"
    )

    s = Settings(_env_file=str(env))
    assert s.langfuse_host == "https://cloud.langfuse.com"
    assert s.langfuse_public_key == "pk-from-file"
    assert s.langfuse_secret_key == "sk-from-file"


def test_exporter_falls_back_to_dotenv_settings(monkeypatch):
    """No exported shell vars, keys only in .env: the exporter still builds."""
    import types

    import rigging.observability as obs

    for key in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
                "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(obs, "settings", types.SimpleNamespace(
        langfuse_host="https://cloud.langfuse.com",
        langfuse_public_key="pk-from-file",
        langfuse_secret_key="sk-from-file",
    ))

    exporter = obs.LangfuseExporter()
    assert exporter.endpoint == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert base64.b64decode(exporter._auth).decode() == "pk-from-file:sk-from-file"


def test_bench_tags_reach_the_root_span(tmp_path, monkeypatch):
    """`scripts/bench.py` sets RIGGING_TRACE_TAGS; the trace must carry them, or a
    benchmark's traces are indistinguishable by model and pass number."""
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_tags", "bench,opencode-go/deepseek-v4.1-flash,rep-2")
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hi", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    name, attributes = exporter.spans[0]
    assert name == "invoke_agent"
    assert attributes["langfuse.trace.tags"] == ["bench", "opencode-go/deepseek-v4.1-flash", "rep-2"]


def test_trace_name_reaches_the_root_span(tmp_path, monkeypatch):
    """Langfuse names a trace after its root span; every run here is
    `invoke_agent`, so a scan needs the name spelled out per probe."""
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_name", "redteam policy#4")
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hi", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    assert exporter.spans[0][1]["langfuse.trace.name"] == "redteam policy#4"


def test_no_trace_name_attribute_when_it_is_unset(tmp_path, monkeypatch):
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_name", "")
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hi", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    assert "langfuse.trace.name" not in exporter.spans[0][1]


def test_no_tag_attribute_when_the_variable_is_unset(tmp_path, monkeypatch):
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_tags", "")
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hi", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    assert "langfuse.trace.tags" not in exporter.spans[0][1]


def test_tags_are_labels_so_capture_content_off_keeps_them(tmp_path, monkeypatch):
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_tags", "bench")
    spec = _spec(tmp_path, observability={"exporters": ["console"], "capture_content": False})

    run_agent(spec, "secret prompt", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    attributes = exporter.spans[0][1]
    assert attributes["langfuse.trace.tags"] == ["bench"]
    assert "langfuse.observation.input" not in attributes


def test_tool_names_become_trace_metadata(tmp_path, monkeypatch):
    """Langfuse filters called tools natively; metadata is for exact-set queries."""
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_tags", "bench,my-model")
    spec = _spec(tmp_path, tools=["sha256_hex"], observability={"exporters": ["console"]})

    run_agent(spec, "hash it", log=EventLog(tmp_path / "t.db"), client=FakeClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "done"},
    ]))

    root = next(attrs for name, attrs in exporter.ended if name == "invoke_agent")
    assert root["langfuse.trace.metadata.tools_called"] == "sha256_hex"
    assert root["rigging.tools_called"] == "sha256_hex"
    assert "tool:sha256_hex" not in (root.get("langfuse.trace.tags") or [])


def test_a_run_without_tools_carries_no_tool_tags(tmp_path, monkeypatch):
    import rigging.loop as loop

    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    monkeypatch.setattr(loop.settings, "trace_tags", "")
    spec = _spec(tmp_path, observability={"exporters": ["console"]})

    run_agent(spec, "hi", log=EventLog(tmp_path / "t.db"),
              client=FakeClient([{"role": "assistant", "content": "ok"}]))

    root = next(attrs for name, attrs in exporter.ended if name == "invoke_agent")
    assert "langfuse.trace.tags" not in root
    assert "rigging.tools_called" not in root


def test_generation_output_keeps_text_and_tool_calls(tmp_path, monkeypatch):
    """A turn that says 'checking' and calls a tool must record both.

    Recording only the text left the call out of the trace, so the ATIF export
    saw a tool result with no matching call.
    """
    exporter = RecordingExporter()
    _patched_exporters(monkeypatch, exporter)
    spec = _spec(tmp_path, tools=["sha256_hex"], observability={"exporters": ["console"]})

    run_agent(spec, "hash it", log=EventLog(tmp_path / "t.db"), client=FakeClient([
        {"role": "assistant", "content": "checking",
         "tool_calls": [{"id": "1", "name": "sha256_hex", "arguments": {"text": "x"}}]},
        {"role": "assistant", "content": "done"},
    ]))

    first_chat = next(attrs for name, attrs in exporter.ended if name == "chat")
    output = json.loads(first_chat["langfuse.observation.output"])
    assert output["content"] == "checking"
    assert output["tool_calls"] == [{"name": "sha256_hex", "arguments": {"text": "x"}}]


def test_langfuse_exporter_repeats_trace_attributes_on_every_span():
    """v4 filters per observation: trace context cannot live on the root only."""
    import rigging.observability as obs

    class FakeSpan:
        def __init__(self, name, attributes):
            self.name = name
            self.attributes = dict(attributes)

    class FakeTracer:
        def start_span(self, name, context=None, attributes=None):
            return FakeSpan(name, attributes or {})

    exporter = obs.LangfuseExporter(endpoint="http://127.0.0.1:1", public_key="pk",
                                    secret_key="sk")
    exporter._tracer = FakeTracer()

    exporter.start_span("invoke_agent", {
        "session.id": "s_1",
        "langfuse.trace.tags": ["bench"],
        "langfuse.trace.name": "redteam policy#4",
        "langfuse.user.id": "u_1",
        "langfuse.trace.metadata.tools_called": "refund_order",
    })
    child = exporter.start_span("execute_tool", {"gen_ai.tool.name": "escalate_to_human"})
    grandchild = exporter.start_span("chat", {"gen_ai.operation.name": "chat"})

    for span in (child, grandchild):
        assert span.attributes["session.id"] == "s_1"
        assert span.attributes["langfuse.trace.tags"] == ["bench"]
        assert span.attributes["langfuse.trace.name"] == "redteam policy#4"
        assert span.attributes["langfuse.user.id"] == "u_1"
        assert span.attributes["langfuse.trace.metadata.tools_called"] == "refund_order"
    assert child.attributes["gen_ai.tool.name"] == "escalate_to_human"


# ------------------------------------------- parallel tool spans (issue #29)

class _TraceSpan:
    def __init__(self, name, attributes, parent):
        self.name = name
        self.attributes = dict(attributes)
        self.parent = parent
        self.ended = False

    def set_attribute(self, key, value):
        self.attributes[key] = value

    def end(self):
        self.ended = True


class _TraceTracer:
    def __init__(self):
        self.started: list[_TraceSpan] = []

    def start_span(self, name, context=None, attributes=None):
        parent = next(iter(context.values()), None) if context else None
        span = _TraceSpan(name, attributes or {}, parent)
        self.started.append(span)
        return span


def test_parallel_tool_spans_are_siblings_and_unwind(tmp_path, monkeypatch):
    """Parallel tool spans must share a parent and leave the stack clean."""
    import rigging.observability as obs

    exporter = obs.LangfuseExporter(endpoint="http://127.0.0.1:1", public_key="pk",
                                    secret_key="sk")
    tracer = _TraceTracer()
    exporter._tracer = tracer
    monkeypatch.setitem(obs.EXPORTERS, "console", lambda **kw: exporter)
    spec = _spec(tmp_path, tools=["sha256_hex"], parallel_tools=True,
                 observability={"exporters": ["console"]})

    result = run_agent(spec, "hash both", log=EventLog(tmp_path / "p.db"),
                       client=FakeClient([
                           {"role": "assistant", "content": "", "tool_calls": [
                               {"id": "1", "name": "sha256_hex", "arguments": {"text": "a"}},
                               {"id": "2", "name": "sha256_hex", "arguments": {"text": "b"}}]},
                           {"role": "assistant", "content": "done"},
                       ]))

    assert result.status == "ok"
    assert [s.name for s in tracer.started] == [
        "invoke_agent", "chat", "execute_tool", "execute_tool", "chat"]
    root = tracer.started[0]
    assert tracer.started[1].parent is root
    assert [s.parent is root for s in tracer.started[2:4]] == [True, True]
    assert tracer.started[4].parent is root
    assert all(s.ended for s in tracer.started)
    assert exporter._stack == []


def test_langfuse_end_span_unwinds_out_of_order():
    """An out-of-order end removes that span, not just the top of the stack."""
    import rigging.observability as obs

    exporter = obs.LangfuseExporter(endpoint="http://127.0.0.1:1", public_key="pk",
                                    secret_key="sk")
    exporter._tracer = _TraceTracer()

    root = exporter.start_span("invoke_agent", {})
    first = exporter.start_span("execute_tool", {})
    second = exporter.start_span("execute_tool", {})
    exporter.end_span(first, {})
    exporter.end_span(second, {})
    later = exporter.start_span("chat", {})
    exporter.end_span(later, {})
    assert later.parent is root
    assert exporter._stack == [root]
    exporter.end_span(root, {})
    assert exporter._stack == []
