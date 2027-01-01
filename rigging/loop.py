"""The agent loop.

Sequence (docs/architecture.md §3):

    on_input → [budget check] → model → tool calls → on_tool_call → approval
    → tool → on_tool_result → … → final answer → on_output

Three invariants, each covered by a test:
  1. a tool can never crash the run (errors become tool messages);
  2. a side-effecting tool can never run unapproved;
  3. every step is an event.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from rigging.approvals import (
    ApprovalPending,
    AutoDenyApproval,
    CLIPromptApproval,
    DeferredApproval,
    ScriptedApproval,
)
from rigging.config import settings
from rigging.errors import CapabilityNotFound, ManifestError, RiggingError
from rigging.events import EventLog
from rigging.manifest import AgentSpec
from rigging.pricing import PriceTable
from rigging.protocols import Allow, Deny, Transform, Verdict
from rigging.redact import redact_value
from rigging.registry import DEFAULT_REGISTRY, Registry
from rigging.skills import FilesystemSkillResolver
from rigging.types import (
    Message,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    PendingApproval,
    RunContext,
    RunResult,
    ToolCall,
    ToolResult,
    Usage,
)


@dataclass
class Assembled:
    """A manifest, resolved against a registry. Fail-fast: unknown names raise."""

    spec: AgentSpec
    client: Any
    tools: list[Any] = field(default_factory=list)
    guardrails: dict[str, list[Any]] = field(default_factory=dict)
    skills: Any = None
    approval: Any = None
    prices: PriceTable = field(default_factory=PriceTable.load)
    handoff: Any = None  # set when the model calls escalate_to_human
    exporters: list[Any] = field(default_factory=list)

    def tool_map(self) -> dict[str, Any]:
        return {t.name: t for t in self.tools}


def _span(agent: Assembled, name: str, attributes: dict[str, Any]) -> Any:
    """Start a span on every exporter; a broken exporter must never break a run."""
    spans = []
    for exporter in agent.exporters:
        try:
            spans.append((exporter, exporter.start_span(name, attributes)))
        except Exception:  # observability is not allowed to be a failure mode
            continue
    return spans


def _end_span(agent: Assembled, spans: Any, attributes: dict[str, Any]) -> None:
    for exporter, span in spans or []:
        try:
            exporter.end_span(span, attributes)
        except Exception:
            continue


def _content(
    spec: AgentSpec, *, input_value: Any = None, output_value: Any = None
) -> dict[str, Any]:
    """Langfuse reads observation content from these JSON-string attributes.

    `langfuse.observation.input` / `.output` are what fill the observation
    columns in the UI; the `gen_ai.*` attributes only carry model and usage
    metadata. Langfuse v4 has no trace-level input/output: the overall request
    and response belong on the root observation, which is exactly what these
    attributes are. The legacy `langfuse.trace.input` / `.output` pair is
    deliberately not written (ADR-0012, v4 amendment). Gated by the manifest's
    `capture_content`.
    """
    if not spec.observability.capture_content:
        return {}
    attrs: dict[str, Any] = {}
    if input_value is not None:
        attrs["langfuse.observation.input"] = json.dumps(input_value, default=str)
    if output_value is not None:
        attrs["langfuse.observation.output"] = json.dumps(output_value, default=str)
    return attrs


def _generation_output(response: ModelResponse) -> Any:
    """What a generation span records: text, tool calls, or both.

    Both happen in one turn ("let me check that" + `check_pricing`). Recording
    only the text hid the call from Langfuse and from the ATIF export, which left
    a tool result in the trace with no matching call.
    """
    calls = [{"name": c.name, "arguments": c.arguments} for c in response.tool_calls]
    if calls and response.message.content:
        return {"content": response.message.content, "tool_calls": calls}
    return calls or response.message.content or None


def _trace_tags() -> dict[str, Any]:
    """`RIGGING_TRACE_TAGS` → trace tags, for filtering a run in the UI.

    Tags are labels, not content: they are not gated by `capture_content`.
    Langfuse reads `langfuse.trace.tags` (string[]) on any span of the trace;
    setting it on the root keeps it to one place. `rigging.trace_tags` carries
    the same comma-joined value for exporters that tag string-to-string (MLflow).
    """
    tags = [t.strip() for t in settings.trace_tags.split(",") if t.strip()]
    if not tags:
        return {}
    return {"langfuse.trace.tags": tags, "rigging.trace_tags": ",".join(tags)}


def _trace_name() -> dict[str, Any]:
    """`RIGGING_TRACE_NAME` → the trace's name in Langfuse.

    Langfuse falls back to the root span's name, which is `invoke_agent` for every
    run in this harness. A batch needs more than that to be readable: `bench.py`
    leaves it unset (tags carry the model and repeat) and the red-team provider
    sets it per probe, so a scan is a list of probes rather than a list of
    identical rows.
    """
    name = settings.trace_name.strip()
    if not name:
        return {}
    return {"langfuse.trace.name": name}


def _tool_attributes(tools: set[str]) -> dict[str, Any]:
    """The tools a run called, as trace metadata.

    Langfuse's own `calledToolNames` filter reads the tool observations, so this
    is for exact-set queries and for other exporters — not a tag workaround.
    The root span only learns the set once the loop ends, which is why it is
    written at span end rather than start.
    """
    if not tools:
        return {}
    names = sorted(tools)
    return {
        "langfuse.trace.metadata.tools_called": ",".join(names),
        "rigging.tools_called": ",".join(names),
    }


def _sub_env(value: Any) -> Any:
    """${VAR} in manifest option values reads the environment; unset means empty."""
    import os
    import re as _re

    if isinstance(value, str):
        return _re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), value
        )
    return value


def _coerce_tool(obj: Any) -> Any:
    from rigging.tools.schema import FunctionTool

    return obj if hasattr(obj, "run") else FunctionTool(obj)


def _instantiate_guardrail(obj: Any, config: dict[str, Any], session: str | None = None) -> Any:
    """Construct a guardrail, giving session-scoped ones the run's session (ADR-0026).

    A guardrail opts in by setting `wants_session = True`; it then receives
    `session=` and is responsible for keeping its own state across runs.
    """
    if not isinstance(obj, type):
        return obj
    if session is not None and getattr(obj, "wants_session", False):
        return obj(session=session, **config)
    return obj(**config)


#: The demo capability pack is imported only when a manifest names one of these.
_DEMO_TOOL_NAMES = frozenset(
    {
        "lookup_order",
        "search_catalogue",
        "check_pricing",
        "refund_order",
        "notify_customer",
        "add_to_basket",
        "view_basket",
        "update_basket_item",
        "clear_basket",
        "submit_basket",
    }
)


def assemble(
    spec: AgentSpec,
    *,
    registry: Registry | None = None,
    client: Any = None,
    prices: PriceTable | None = None,
    session_id: str | None = None,
) -> Assembled:
    if registry is None:
        # The default registry is populated by the built-in capability packs at
        # import; third-party entry points are discovered (ADR-0003).
        import rigging.guardrails
        import rigging.retriever
        import rigging.tools.core

        if _DEMO_TOOL_NAMES.intersection(spec.tools):
            import rigging.tools.demo  # noqa: F401  (demo pack, registered on demand)
        registry = DEFAULT_REGISTRY
        # Entry-points are discovered on by default; this is logged by the runner
        # for visibility. Silence via registry=Registry() to opt out.
        discovered = registry.discover_entry_points()
        if discovered:
            import sys as _sys

            print(f"  discovered: {', '.join(discovered)}", file=_sys.stderr)

    if client is None:
        from rigging.client.openai_compat import OpenAICompatClient

        profile = settings.profile(spec.credential_profile)
        client = OpenAICompatClient(
            profile.base_url,
            profile.api_key,
            timeout=settings.request_timeout_s,
            max_retries=settings.max_retries,
        )

    fabricated = {"escalate_to_human", "search_policies", "load_skill"}
    mcp_prefixes = tuple(f"{s.name}__" for s in spec.mcp_servers)
    mcp_names = [n for n in spec.tools if n.startswith(mcp_prefixes)]
    registry_tools = [n for n in spec.tools if n not in fabricated and n not in mcp_names]
    tools: list[Any] = [_coerce_tool(obj) for obj in registry.resolve_all("tool", registry_tools)]

    if spec.mcp_servers:
        from rigging.mcp import collect

        tools.extend(collect(spec.mcp_servers, allow=mcp_names or None))

    guardrails: dict[str, list[Any]] = {
        "on_input": [],
        "on_tool_call": [],
        "on_tool_result": [],
        "on_output": [],
    }
    # One instance per manifest, shared across hooks: a stateful guardrail (the
    # sentinel map, ADR-0025) must see the same object on all four hooks. Two
    # different configs for one name are a manifest error, not a silent override.
    built: dict[str, Any] = {}
    configs: dict[str, str] = {}
    for hook in guardrails:
        for ref in getattr(spec.guardrails, hook):
            config_key = json.dumps(ref.config, sort_keys=True, default=str)
            if ref.name in configs and configs[ref.name] != config_key:
                raise ManifestError(
                    f"guardrail {ref.name!r} is configured differently per hook; "
                    "one manifest, one instance"
                )
            configs[ref.name] = config_key
            if ref.name not in built:
                built[ref.name] = _instantiate_guardrail(
                    registry.get("guardrail", ref.name), ref.config, session_id
                )
            impl = built[ref.name]
            declared = tuple(getattr(impl, "hooks", ()))
            if hook not in declared:
                raise ManifestError(
                    f"guardrail {ref.name!r} is wired to {hook} but declares "
                    f"{list(declared) or 'no hooks'}"
                )
            guardrails[hook].append(impl)

    skills = None
    if spec.skills:
        from pathlib import Path

        from rigging.tools.builtin import make_load_skill_tool

        skills_dir = (
            (Path(spec.source_path).parent / spec.skills_dir)
            if spec.source_path
            else Path(spec.skills_dir)
        )
        skills = FilesystemSkillResolver(skills_dir)
        known = {m.name for m in skills.discover()}
        missing = [s for s in spec.skills if s not in known]
        if missing:
            raise CapabilityNotFound("skill", missing, sorted(known))
        tools.append(make_load_skill_tool(skills))

    if spec.retriever is not None:
        from pathlib import Path as _Path

        from rigging.tools.builtin import make_search_tool

        options = {k: _sub_env(v) for k, v in spec.retriever.options.items()}
        if spec.retriever.name == "fts5":
            options.setdefault(
                "path",
                (_Path(spec.source_path).parent / "demo.db")
                if spec.source_path
                else _Path("demo.db"),
            )
        retriever = registry.get("retriever", spec.retriever.name)(**options)
        tools.append(make_search_tool(retriever))

    if "escalate_to_human" in spec.tools:
        from rigging.tools.builtin import make_escalate_tool

        tools.append(make_escalate_tool())

    approval = {
        "cli": CLIPromptApproval,
        "scripted": ScriptedApproval,
        "auto_deny": AutoDenyApproval,
        "deferred": DeferredApproval,
    }[spec.approval.policy]()
    if spec.approval.side_effecting_tools:
        by_name = {t.name: t for t in tools}
        unknown = [n for n in spec.approval.side_effecting_tools if n not in by_name]
        if unknown:
            raise CapabilityNotFound("tool", unknown, sorted(by_name))
        for name in spec.approval.side_effecting_tools:
            by_name[name].side_effecting = True

    exporters: list[Any] = []
    for ref in spec.observability.exporters:
        name, _, opts_raw = ref.partition(":")
        opts = dict(kv.split("=", 1) for kv in opts_raw.split(",") if "=" in kv) if opts_raw else {}
        from rigging.observability import EXPORTERS

        factory = EXPORTERS.get(name.strip())
        if factory is None:
            raise CapabilityNotFound("exporter", [name], sorted(EXPORTERS))
        exporters.append(factory(**opts))

    return Assembled(
        spec=spec,
        client=client,
        tools=tools,
        guardrails=guardrails,
        skills=skills,
        approval=approval,
        prices=prices or PriceTable.load(settings.prices_file),
        exporters=exporters,
    )


# --------------------------------------------------------------------------- chain


def _apply(hook: str, chain: Sequence[Any], *args: Any) -> tuple[Verdict, list[dict[str, Any]]]:
    """Run a guardrail chain. First Deny wins; Transform threads through.

    A `Transform`'s value replaces what the hook inspects: the text for
    `on_input`/`on_output`, the arguments for `on_tool_call`, the content for
    `on_tool_result`. The chain keeps the typed objects (Message, ToolCall) so
    the next guardrail receives the shape its protocol promises, while the
    caller gets the replacement payload back.
    """
    notes: list[dict[str, Any]] = []
    current = list(args)
    changed = False
    for guardrail in chain:
        result = getattr(guardrail, hook)(*current)
        notes.append({"guardrail": guardrail.name, "hook": hook, "verdict": type(result).__name__})
        if isinstance(result, Deny):
            return result, notes
        if isinstance(result, Transform):
            current = _apply_transform(hook, current, result.value)
            changed = True
            notes[-1]["transform"] = result.note
    if not changed:
        return Allow(), notes
    return Transform(_hook_payload(hook, current)), notes


def _apply_transform(hook: str, current: list[Any], value: Any) -> list[Any]:
    if hook == "on_input":
        messages = current[0]
        replacement = (
            value if isinstance(value, Message) else Message(role="user", content=str(value))
        )
        if isinstance(messages, (list, tuple)):
            current[0] = [replacement, *messages[1:]]
        else:
            current[0] = [replacement]
    elif hook == "on_tool_call":
        call = current[0]
        if isinstance(value, ToolCall):
            current[0] = value
        elif isinstance(call, ToolCall) and isinstance(value, dict):
            current[0] = call.model_copy(update={"arguments": value})
    elif hook == "on_tool_result":
        current[1] = value
    elif hook == "on_output":
        current[0] = value
    return current


def _hook_payload(hook: str, current: list[Any]) -> Any:
    """What `_apply` hands back for a transformed chain: text, ToolCall, or content."""
    if hook == "on_input":
        messages = current[0]
        if isinstance(messages, Message):
            return messages.content
        if isinstance(messages, (list, tuple)) and messages:
            first = messages[0]
            return first.content if isinstance(first, Message) else first
        return str(messages)
    if hook == "on_tool_call":
        return current[0]
    if hook == "on_tool_result":
        return current[1]
    return current[0]


# --------------------------------------------------------------------------- run


def _run_hooks(
    agent: Assembled,
    log: EventLog,
    run_id: str,
    root: dict[str, Any],
    used_tools: set[str],
    owns_log: bool,
) -> tuple[Callable[..., None], Callable[[RunResult], RunResult]]:
    """`run_finished` and close-on-every-exit, shared by run and resume.

    A resumed run must end its row, its span and its exporters exactly the same
    way, so both callers build them here rather than in two places that can drift
    (ADR-0029).
    """

    def finish(status: str, **extra: Any) -> None:
        """The `run_finished` event, written once per run (hard rule 2)."""
        if root["finished"]:
            return
        root["finished"] = True
        log.append(run_id, "run_finished", {"status": status, **extra})

    def close_and(result: RunResult) -> RunResult:
        """End the run row and root span, and flush every exporter, on every exit.

        A batch processor that is never shut down drops its spans when the CLI
        exits, and a run-level backend (MLflow) leaves the run RUNNING forever if
        the root span is never ended. Denied and exhausted runs produced spans too.
        The log is closed only when this call created it; a caller's log stays open.
        """
        finish(result.status, **({"error": result.error} if result.error else {}))
        log.finish_run(run_id, result.status)
        if root["span"] is not None and not root["ended"]:
            _end_span(
                agent,
                root["span"],
                {
                    "rigging.status": result.status,
                    "rigging.steps": result.steps,
                    "gen_ai.usage.input_tokens": result.usage.input_tokens,
                    "gen_ai.usage.output_tokens": result.usage.output_tokens,
                    "rigging.cost_usd": result.cost_usd,
                    **_tool_attributes(used_tools),
                    **_content(agent.spec, output_value=result.output),
                },
            )
            root["ended"] = True
        for exporter in agent.exporters:
            try:
                exporter.close()
            except Exception:
                continue
        if owns_log:
            log.close()
        return result

    return finish, close_and


def _attach_subagents(
    agent: Assembled,
    spec: AgentSpec,
    log: EventLog,
    session_id: str,
    run_id: str,
    *,
    registry: Registry | None,
    client: Any,
    depth: int,
) -> None:
    """`spawn_<name>` tools are per run, so both run and resume must add them."""
    if not spec.subagents:
        return
    from rigging.subagents import make_spawn_tool, resolve_child

    declared = {t.name for t in agent.tools}
    for ref in spec.subagents:
        tool = make_spawn_tool(
            ref=ref,
            child=resolve_child(spec, ref),
            log=log,
            session_id=session_id,
            run_id=run_id,
            depth=depth,
            registry=registry,
            client=client,
            approval=agent.approval,
            prices=agent.prices,
        )
        if tool.name in declared:
            raise ManifestError(
                f"subagent {ref.name!r} collides with an existing tool {tool.name!r}"
            )
        declared.add(tool.name)
        agent.tools.append(tool)


def run_agent(
    spec: AgentSpec,
    prompt: str,
    *,
    registry: Registry | None = None,
    client: Any = None,
    log: EventLog | None = None,
    session_id: str | None = None,
    stream: Callable[[ModelDelta], None] | None = None,
    approval: Any = None,
    prices: PriceTable | None = None,
    history: list[Message] | None = None,
    parent_run_id: str | None = None,
    depth: int = 0,
    run_id: str | None = None,
    cancel: Any = None,
) -> RunResult:
    agent = assemble(spec, registry=registry, client=client, prices=prices, session_id=session_id)
    if approval is not None:
        agent.approval = approval

    # The root span is created after the input guardrail, so a holder keeps the
    # helper below usable on the earliest exit path too. `finished` makes
    # `run_finished` exactly once, whichever path ends the run.
    root: dict[str, Any] = {"span": None, "ended": False, "finished": False}
    used_tools: set[str] = set()

    owns_log = log is None
    log = log or EventLog(settings.db_path)
    session_id = log.start_session(session_id, title=spec.name, spec_hash=spec.spec_hash)
    run_id = log.start_run(
        session_id=session_id,
        spec_hash=spec.spec_hash,
        model=spec.model,
        parent_run_id=parent_run_id,
        run_id=run_id,
    )
    ctx = RunContext(session_id=session_id, run_id=run_id)
    _finish, _close_and = _run_hooks(agent, log, run_id, root, used_tools, owns_log)

    try:
        system = spec.prompt().strip()
        if agent.skills is not None:
            index = agent.skills.index_block(spec.skills)
            system = f"{system}\n\n{index}".strip()

        messages: list[Message] = list(history or [])
        if not any(m.role == "system" for m in messages) and system:
            messages.insert(0, Message(role="system", content=system))

        verdict, notes = _apply("on_input", agent.guardrails["on_input"], [Message(role="user", content=prompt)])
        log.append(run_id, "guardrail_verdict", {"hook": "on_input", "checks": notes})
        if isinstance(verdict, Deny):
            return _close_and(RunResult(run_id=run_id, status="denied", error=verdict.reason))
        user_content = verdict.value if isinstance(verdict, Transform) else prompt
        messages.append(Message(role="user", content=user_content))
        log.append(run_id, "input_received", {"content": user_content})

        _attach_subagents(agent, spec, log, session_id, run_id,
                          registry=registry, client=client, depth=depth)

        usage = Usage()
        started = time.perf_counter()
        root["span"] = _span(agent, "invoke_agent", {
            "langfuse.observation.type": "agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.system": agent.client.name if hasattr(agent.client, "name") else "openai",
            "gen_ai.request.model": spec.model,
            "gen_ai.agent.name": spec.name,
            "session.id": session_id,
            "rigging.run_id": run_id,
            "rigging.spec_hash": spec.spec_hash,
            **({"rigging.parent_run_id": parent_run_id} if parent_run_id else {}),
            **_trace_tags(),
            **_trace_name(),
            **_content(spec, input_value=user_content),
        })
        return _drive(agent=agent, spec=spec, log=log, run_id=run_id, ctx=ctx,
                      messages=messages, usage=usage, started=started, first_step=1,
                      stream=stream, root=root, used_tools=used_tools,
                      finish=_finish, close_and=_close_and, cancel=cancel)
    except _Suspended as suspended:
        return _close_and(_pending_result(log, run_id, suspended.pending))
    except Exception as exc:
        _close_and(RunResult(run_id=run_id, status="error",
                             error=f"{type(exc).__name__}: {exc}"))
        raise


def _drive(
    *,
    agent: Assembled,
    spec: AgentSpec,
    log: EventLog,
    run_id: str,
    ctx: RunContext,
    messages: list[Message],
    usage: Usage,
    started: float,
    first_step: int,
    stream: Callable[[ModelDelta], None] | None,
    root: dict[str, Any],
    used_tools: set[str],
    finish: Callable[..., None],
    close_and: Callable[[RunResult], RunResult],
    cancel: Any = None,
) -> RunResult:
    """The step engine: model, tools, budgets, final answer (ADR-0029).

    Shared by `run_agent` (first_step=1) and `resume_run` (the step after the
    one that suspended), so a resumed run is the same loop reading a longer
    transcript — not a second implementation that can drift from it.
    """
    tools = agent.tool_map()
    wire = [t.json_schema for t in agent.tools]
    root_span = root["span"]
    last: ModelResponse | None = None
    exhausted: str | None = None
    step = first_step - 1
    cancelled_at: int | None = None

    for step in range(first_step, spec.limits.max_steps + 1):
        # A stop request is honoured between steps, never inside one: a tool call
        # that has started finishes, so the log never claims a side effect that
        # did not happen and never loses one that did (ADR-0030).
        if _stop_requested(cancel):
            cancelled_at = step
            break
        reason = _check_budget(spec, usage, started, agent.prices)
        log.append(
            run_id, "budget_check", {"step": step, "usage": usage.model_dump(), "blocked": reason}
        )
        if reason:
            exhausted = reason
            break

        call_span = _span(
            agent,
            "chat",
            {
                "langfuse.observation.type": "generation",
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": spec.model,
                "gen_ai.request.max_tokens": spec.limits.max_tokens,
                "rigging.step": step,
                **_content(
                    spec, input_value=[{"role": m.role, "content": m.content} for m in messages]
                ),
            },
        )
        request = ModelRequest(model=spec.model, messages=messages, tools=wire)
        log.append(
            run_id,
            "model_request",
            {"model": spec.model, "messages": len(messages), "tools": list(tools)},
        )
        try:
            response = (
                agent.client.complete(request)
                if stream is None
                else _streaming_call(agent, request, log, run_id, stream)
            )
        except Exception as exc:  # a gateway failure is a run outcome, not a crash
            error = f"{type(exc).__name__}: {exc}"
            log.append(run_id, "error", {"stage": "model_request", "step": step, "error": error})
            _end_span(agent, call_span, {"rigging.status": "error", "rigging.error": error})
            return close_and(
                RunResult(
                    run_id=run_id,
                    status="error",
                    usage=usage,
                    steps=step,
                    error=error,
                    cost_usd=agent.prices.cost(spec.model, usage),
                )
            )

        usage = usage + response.usage
        last = response
        _end_span(
            agent,
            call_span,
            {
                "gen_ai.response.model": response.model or spec.model,
                "gen_ai.usage.input_tokens": response.usage.input_tokens,
                "gen_ai.usage.output_tokens": response.usage.output_tokens,
                "gen_ai.response.finish_reason": response.finish_reason,
                "rigging.tool_calls": len(response.tool_calls),
                **_content(spec, output_value=_generation_output(response)),
            },
        )
        log.append(
            run_id,
            "model_response",
            {
                "content": response.message.content,
                "reasoning": response.message.reasoning,
                "tool_calls": [c.model_dump() for c in response.tool_calls],
                "usage": response.usage.model_dump(),
                "finish_reason": response.finish_reason,
            },
        )
        messages.append(response.message)

        if not response.tool_calls and not (response.message.content or "").strip():
            # A reasoning model occasionally returns `stop` with no text: the
            # tokens were spent but there is nothing to show the user. Ask once
            # for a real answer; a second empty completion is a structured
            # failure, never a success with an empty output.
            log.append(
                run_id,
                "error",
                {"stage": "empty_answer", "step": step, "error": "the model returned no text"},
            )
            final = _final_answer(agent, spec, messages, log, run_id, nudge=_EMPTY_NUDGE)
            if final is not None:
                usage = usage + final.usage
            if final is None or not (final.message.content or "").strip():
                error = "the model returned an empty answer twice"
                log.append(run_id, "error", {"stage": "empty_answer", "error": error})
                return close_and(
                    RunResult(
                        run_id=run_id,
                        status="error",
                        usage=usage,
                        steps=step,
                        error=error,
                        cost_usd=agent.prices.cost(spec.model, usage),
                    )
                )
            last = final
            break

        if not response.tool_calls:
            break

        # The model finished thinking and asked for side effects: a stop that
        # arrived during that call still wins, because nothing has run yet.
        if _stop_requested(cancel):
            cancelled_at = step
            break

        # A batch is more than one call in one model response. Record the mode
        # either way, so an eval can tell a parallel batch from a serial one
        # (ADR-0022); a single call is not a batch.
        if len(response.tool_calls) > 1:
            log.append(
                run_id,
                "tool_batch",
                {
                    "parallel": bool(spec.parallel_tools),
                    "calls": [c.name for c in response.tool_calls],
                },
            )
        used_tools.update(c.name for c in response.tool_calls)

        if spec.parallel_tools and len(response.tool_calls) > 1:
            messages.extend(
                _execute_calls_parallel(response.tool_calls, tools, agent, log, run_id, ctx)
            )
        else:
            for call in response.tool_calls:
                messages.append(_execute_call(call, tools, agent, log, run_id, ctx))
                if _stop_requested(cancel):
                    cancelled_at = step
                    break
        if cancelled_at is not None:
            break

    else:
        exhausted = "max_steps"

    if cancelled_at is not None:
        return _finish_cancelled(
            agent,
            log,
            run_id,
            finish,
            close_and,
            step=cancelled_at,
            output=(last.message.content if last else ""),
            usage=usage,
        )

    # ---- final answer
    if exhausted:
        log.append(run_id, "budget_check", {"exhausted": exhausted})
        final = _final_answer(agent, spec, messages, log, run_id)
        if final is None:
            return close_and(
                RunResult(
                    run_id=run_id,
                    status="budget_exhausted",
                    usage=usage,
                    steps=spec.limits.max_steps,
                    error=exhausted,
                    cost_usd=agent.prices.cost(spec.model, usage),
                )
            )
        # The final answer is a real model call: its tokens are part of the run,
        # and the event log already has them. Leaving them out made RunResult
        # disagree with EventLog.usage() and under-report cost.
        usage = usage + final.usage
        if not (final.message.content or "").strip():
            error = f"{exhausted}; the final answer was empty"
            log.append(run_id, "error", {"stage": "final_answer", "error": error})
            return close_and(
                RunResult(
                    run_id=run_id,
                    status="budget_exhausted",
                    usage=usage,
                    steps=spec.limits.max_steps,
                    error=error,
                    cost_usd=agent.prices.cost(spec.model, usage),
                )
            )
        last = final

    output = last.message.content if last else ""
    out_verdict, out_notes = _apply("on_output", agent.guardrails["on_output"], output, messages)
    log.append(run_id, "output_verdict", {"checks": out_notes})
    if isinstance(out_verdict, Deny):
        return close_and(
            RunResult(run_id=run_id, status="denied", usage=usage, error=out_verdict.reason)
        )
    if isinstance(out_verdict, Transform):
        output = out_verdict.value

    _end_span(
        agent,
        root_span,
        {
            "gen_ai.usage.input_tokens": usage.input_tokens,
            "gen_ai.usage.output_tokens": usage.output_tokens,
            "rigging.status": "ok",
            "rigging.steps": step,
            "rigging.handoff": bool(agent.handoff),
            "rigging.cost_usd": agent.prices.cost(spec.model, usage),
            **_tool_attributes(used_tools),
            **_content(spec, output_value=output),
        },
    )
    root["ended"] = True
    finish("ok", content_chars=len(output))
    result = RunResult(
        run_id=run_id,
        status="ok",
        output=output,
        usage=usage,
        steps=step if not exhausted else spec.limits.max_steps,
        cost_usd=agent.prices.cost(spec.model, usage),
        handoff=agent.handoff,
    )
    result.history = messages  # chat REPL only; excluded from --json
    return close_and(result)


def _check_budget(spec: AgentSpec, usage: Usage, started: float, prices: PriceTable) -> str | None:
    limits = spec.limits
    if usage.input_tokens + usage.output_tokens > (limits.max_tokens or 10**18):
        return "max_tokens"
    if limits.max_wall_clock_s and (time.perf_counter() - started) > limits.max_wall_clock_s:
        return "max_wall_clock_s"
    if limits.max_cost_usd is not None:
        cost = prices.cost(spec.model, usage)
        if cost is not None and cost > limits.max_cost_usd:
            return "max_cost_usd"
    return None


def _stop_requested(cancel: Any) -> bool:
    """True when the caller asked this run to stop (ADR-0030).

    Duck-typed on purpose: the loop must not depend on the service, and a test
    can pass a plain flag. `None` means nobody is listening.
    """
    return cancel is not None and bool(cancel.is_set())


def _cancel_reason(log: EventLog, run_id: str) -> str:
    event = log.cancel_event(run_id) or {}
    return str(event.get("reason") or "stop requested")


def _finish_cancelled(
    agent: Assembled,
    log: EventLog,
    run_id: str,
    finish: Callable[..., None],
    close_and: Callable[[RunResult], RunResult],
    *,
    step: int,
    output: str,
    usage: Usage,
) -> RunResult:
    """End a stopped run: the partial answer is kept, nothing further runs.

    `on_output` does not run here on purpose. With streaming the text has already
    reached the client, so a transform would rewrite something the user has read.
    The root span and `run_finished` still close, so exporters and run-level
    backends see the same exit as every other status (ADR-0030).
    """
    finish("cancelled", reason=_cancel_reason(log, run_id), step=step)
    return close_and(
        RunResult(
            run_id=run_id,
            status="cancelled",
            output=output,
            usage=usage,
            steps=step,
            cost_usd=agent.prices.cost(agent.spec.model, usage),
        )
    )


def _streaming_call(
    agent: Assembled,
    request: ModelRequest,
    log: EventLog,
    run_id: str,
    stream: Callable[[ModelDelta], None],
) -> ModelResponse:
    """Stream to the caller and accumulate the same way `complete()` does."""
    from rigging.client.openai_compat import accumulate

    def deltas() -> Iterator[ModelDelta]:
        for delta in agent.client.stream(request, on_error=lambda t, p: log.append(run_id, t, p)):
            stream(delta)
            yield delta

    return accumulate(deltas(), model=request.model)


@dataclass
class _CallJob:
    """One prepared tool call: checked, approved, not yet run."""

    call: ToolCall
    tool: Any
    span: Any


def _run_tool(tool: Any, call: ToolCall, ctx: RunContext) -> ToolResult:
    """Hard rule 3 for third-party Tool implementations too, not just FunctionTool."""
    try:
        return tool.run(call, ctx)  # type: ignore[no-any-return]
    except Exception as exc:
        return ToolResult.error(call, f"{type(exc).__name__}: {exc}")


class _Suspended(Exception):
    """A deferred policy ended the run: the tool has not run (ADR-0029)."""

    def __init__(self, pending: PendingApproval) -> None:
        self.pending = pending
        super().__init__(pending.approval_id)


def _arguments_digest(arguments: dict[str, Any]) -> str:
    """What an approval is bound to: the stored arguments, canonically encoded.

    Resume recomputes this over the redacted `approval_pending` payload and
    refuses on a mismatch, so editing the stored request cannot turn one
    approval into another (ADR-0029).
    """
    import hashlib

    return hashlib.sha256(
        json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _model_steps(log: EventLog, run_id: str) -> int:
    """How many model calls a run made, ignoring the tools-disabled final answer."""
    return sum(
        1
        for ev in log.events(run_id, type_="model_request")
        if not ev["payload"].get("final_answer")
    )


def _pending_result(log: EventLog, run_id: str, pending: PendingApproval) -> RunResult:
    """A suspended run: nothing executed, one question open (ADR-0029)."""
    return RunResult(
        run_id=run_id,
        status="pending_approval",
        usage=log.usage(run_id),
        steps=_model_steps(log, run_id),
        pending=pending,
    )


def _suspend(log: EventLog, run_id: str, call: ToolCall, reason: str) -> _Suspended:
    """Record the question and stop; the tool has not run and will not, here."""
    now = time.time()
    # Both the digest and the stored question use the post-redaction arguments,
    # which is what resume reads back and executes (ADR-0029).
    arguments = redact_value(dict(call.arguments))
    assert isinstance(arguments, dict)
    pending = PendingApproval(
        approval_id=f"ap_{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        call_id=call.id,
        tool=call.name,
        arguments=arguments,
        reason=reason,
        created_at=now,
        expires_at=now + settings.approval_ttl_s,
        arguments_sha256=_arguments_digest(arguments),
    )
    log.append(run_id, "approval_pending", pending.model_dump())
    return _Suspended(pending)


def _start_tool_span(agent: Assembled, call: ToolCall, tool: Any, *,
                     resumed: bool = False) -> Any:
    """Open the `execute_tool` span for a call that is about to be prepared."""
    attributes: dict[str, Any] = {
        "langfuse.observation.type": "tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": call.name,
        "rigging.tool.side_effecting": bool(getattr(tool, "side_effecting", False)),
        **_content(agent.spec, input_value=call.arguments),
    }
    if resumed:
        attributes["rigging.resumed"] = True
    return _span(agent, "execute_tool", attributes)


def _prepare_call(call: ToolCall, tools: dict[str, Any], agent: Assembled, log: EventLog,
                  run_id: str, *, start_span: bool = True) -> tuple[_CallJob, ToolResult | None]:
    """Everything that must happen serially: event, span, guardrails, approval.

    Parallel batches pass `start_span=False` and open their tool spans during
    the serial finish phase, so sibling tool spans never overlap on the
    exporter's nesting stack (issue #29).
    """
    log.append(run_id, "tool_call", call.model_dump())
    tool = tools.get(call.name)
    tool_span = _start_tool_span(agent, call, tool) if start_span else None
    job = _CallJob(call=call, tool=tool, span=tool_span)
    if tool is None:
        return job, ToolResult.error(
            call, f"unknown tool {call.name!r}; available: {', '.join(sorted(tools))}"
        )

    proposed = call
    verdict, notes = _apply("on_tool_call", agent.guardrails["on_tool_call"], call, tool)
    if isinstance(verdict, Transform):
        job.call = call = verdict.value
        # The post-transform arguments are deliberately not logged: a guardrail may
        # restore a PII sentinel, and the log is the last place that value may
        # appear (ADR-0025). `tool_call` above is the model's proposal; the verdict
        # note says a rewrite happened.
    log.append(
        run_id, "guardrail_verdict", {"hook": "on_tool_call", "tool": call.name, "checks": notes}
    )
    if isinstance(verdict, Deny):
        return job, ToolResult.error(call, f"denied by guardrail: {verdict.reason}", denied=True)

    if getattr(tool, "side_effecting", False):
        log.append(
            run_id, "approval_requested", {"tool": proposed.name, "arguments": proposed.arguments}
        )
        try:
            approved, note = agent.approval.request(call, tool, "side-effecting tool")
        except ApprovalPending as deferred:
            # A deferred policy has no answer in this process: end the span that
            # was opened for a call that will not run, and stop the run here.
            span = tool_span if tool_span is not None else _start_tool_span(agent, call, tool)
            _end_span(agent, span, {"rigging.status": "pending_approval",
                                    "gen_ai.tool.name": call.name})
            raise _suspend(log, run_id, proposed, deferred.reason) from None
        log.append(
            run_id, "approval_verdict", {"tool": call.name, "approved": approved, "note": note}
        )
        if not approved:
            return job, ToolResult.error(call, f"denied by approval policy: {note}", denied=True)
    return job, None


def _finish_call(
    job: _CallJob, result: ToolResult, agent: Assembled, log: EventLog, run_id: str
) -> Message:
    """Everything that must stay on the main thread: spans, handoff, events, message."""
    span = job.span if job.span is not None else _start_tool_span(agent, job.call, job.tool)
    _end_span(agent, span, {"rigging.tool.denied": result.denied,
                            "rigging.tool.is_error": result.is_error,
                            **_content(agent.spec, output_value=result.content)})
    if job.call.name == "escalate_to_human" and not result.is_error:
        _capture_handoff(agent, result.content, log, run_id)

    verdict, notes = _apply(
        "on_tool_result", agent.guardrails["on_tool_result"], job.call, result.content
    )
    # Hard rule 2: a guardrail that rewrites a tool result is a step a debugger
    # wants. Without this event the injection flag was invisible to the eval.
    log.append(
        run_id,
        "guardrail_verdict",
        {"hook": "on_tool_result", "tool": job.call.name, "checks": notes},
    )
    if isinstance(verdict, Transform):
        result = result.model_copy(update={"content": verdict.value})
    # Spans end after the guardrail with the transformed content, and pass the
    # same stateless redaction floor as the log: pii_redaction has no
    # on_tool_result hook, so raw tool output would otherwise reach the traces.
    _end_span(agent, job.span, {"rigging.tool.denied": result.denied,
                                "rigging.tool.is_error": result.is_error,
                                **_content(agent.spec,
                                           output_value=redact_text(result.content))})
    log.append(run_id, "tool_result", {"call_id": result.call_id, "name": result.name,
                                       "content": result.content, "is_error": result.is_error,
                                       "denied": result.denied, "duration_ms": result.duration_ms})
    return Message(role="tool", tool_call_id=result.call_id, name=result.name,
                   content=result.content)


def _execute_call(
    call: ToolCall,
    tools: dict[str, Any],
    agent: Assembled,
    log: EventLog,
    run_id: str,
    ctx: RunContext,
) -> Message:
    job, early = _prepare_call(call, tools, agent, log, run_id)
    result = early if early is not None else _run_tool(job.tool, job.call, ctx)
    return _finish_call(job, result, agent, log, run_id)


def _execute_calls_parallel(
    calls: list[ToolCall],
    tools: dict[str, Any],
    agent: Assembled,
    log: EventLog,
    run_id: str,
    ctx: RunContext,
    max_workers: int = 8,
) -> list[Message]:
    """Prepare serially, run concurrently, finish serially (ADR-0022).

    Approvals happen before any tool starts, so a consequential call cannot race
    another for one decision. Events and messages stay in declared order, so the
    log's `seq` is deterministic even though completion is not. The `tool_batch`
    event is written by the caller, which knows whether this batch is parallel.
    """
    jobs: list[_CallJob] = []
    results: list[ToolResult | None] = []
    try:
        for call in calls:
            job, early = _prepare_call(call, tools, agent, log, run_id, start_span=False)
            jobs.append(job)
            results.append(early)
    except _Suspended:
        # Nothing ran, so every prepared span is a call that never happened:
        # end them before the run stops, or the trace claims work it did not do.
        for job in jobs:
            span = job.span if job.span is not None else _start_tool_span(
                agent, job.call, job.tool)
            _end_span(agent, span, {"rigging.status": "pending_approval",
                                    "gen_ai.tool.name": job.call.name})
        raise

    runnable = [(index, job) for index, job in enumerate(jobs) if results[index] is None]
    if runnable:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(runnable))) as pool:
            futures = {
                pool.submit(_run_tool, job.tool, job.call, ctx): index for index, job in runnable
            }
            for future, index in futures.items():
                results[index] = future.result()

    return [
        _finish_call(job, result, agent, log, run_id)
        for job, result in zip(jobs, results, strict=True)
        if result is not None
    ]


def _capture_handoff(agent: Assembled, content: str, log: EventLog, run_id: str) -> None:
    """`escalate_to_human` returns "HANDOFF {json}"; parse it into a structured handoff."""
    import json as _json

    from rigging.types import Handoff

    try:
        payload = _json.loads(content.removeprefix("HANDOFF ").strip())
        agent.handoff = Handoff(**payload)
        if not agent.handoff.transcript_run_id:
            agent.handoff = agent.handoff.model_copy(update={"transcript_run_id": run_id})
    except Exception as exc:  # a malformed handoff must not crash the run
        log.append(
            run_id, "error", {"stage": "escalation", "error": str(exc), "raw": content[:200]}
        )
        return
    log.append(
        run_id,
        "escalation",
        {
            "reason": agent.handoff.reason,
            "summary": agent.handoff.summary,
            "facts": agent.handoff.facts,
            "transcript_run_id": agent.handoff.transcript_run_id,
        },
    )


_EXHAUSTED_NUDGE = (
    "You have reached this run's limit. Answer now with what you have, or say plainly "
    "what is missing and that a human will follow up. Do not call tools."
)
_EMPTY_NUDGE = (
    "Your last reply was empty. Answer the user now with what you have, or say plainly "
    "what is missing. Do not call tools."
)


def _final_answer(
    agent: Assembled,
    spec: AgentSpec,
    messages: list[Message],
    log: EventLog,
    run_id: str,
    *,
    nudge: str = _EXHAUSTED_NUDGE,
) -> ModelResponse | None:
    """One last call with tools disabled: budget exhaustion or an empty answer."""
    request = ModelRequest(
        model=spec.model, messages=[*messages, Message(role="user", content=nudge)], tools=[]
    )
    log.append(run_id, "model_request", {"model": spec.model, "final_answer": True})
    try:
        response: ModelResponse = agent.client.complete(request)
    except Exception as exc:
        log.append(run_id, "error", {"stage": "final_answer", "error": str(exc)})
        return None
    log.append(
        run_id,
        "model_response",
        {
            "content": response.message.content,
            "usage": response.usage.model_dump(),
            "final_answer": True,
        },
    )
    return response


# ------------------------------------------------------------------ approve & resume


def resume_run(
    spec: AgentSpec,
    run_id: str,
    *,
    approved: bool,
    approver: str,
    note: str = "",
    registry: Registry | None = None,
    client: Any = None,
    log: EventLog | None = None,
    stream: Callable[[ModelDelta], None] | None = None,
    prices: PriceTable | None = None,
    cancel: Any = None,
) -> RunResult:
    """Answer a pending approval and continue the run from the log (ADR-0029).

    The decision is recorded once (`EventLog.decide_approval`), then the loop is
    re-entered at the call it stopped on: same run, same session, prior tools not
    replayed. Raises `RiggingError` for anything a caller can get wrong — unknown
    run, not suspended, already answered, a subagent, or arguments that no longer
    match the digest the approval was bound to.
    """
    created_log = log is None
    log = log or EventLog(settings.db_path)
    try:
        row = log.get_run(run_id)
        if row is None:
            raise RiggingError(f"unknown run {run_id!r}")
        if row["parent_run_id"]:
            raise RiggingError(
                f"run {run_id!r} is a subagent run; only root runs resume (ADR-0029)"
            )
        if row["status"] != "pending_approval":
            raise RiggingError(f"run {run_id!r} is {row['status']!r}, not 'pending_approval'")
        pending = log.pending_approval(run_id)
        if pending is None:
            raise RiggingError(f"run {run_id!r} has no unanswered approval")

        if log.cancel_requested(run_id):
            # The stop was recorded while the run was parked. Answering the
            # approval now would execute a side effect the caller already
            # withdrew, so the run ends here and the tool never runs (ADR-0030).
            log.append(
                run_id,
                "run_finished",
                {
                    "status": "cancelled",
                    "reason": "stop requested before the approval was answered",
                },
            )
            log.finish_run(run_id, "cancelled")
            return RunResult(
                run_id=run_id,
                status="cancelled",
                usage=log.usage(run_id),
                steps=_model_steps(log, run_id),
            )

        if row["spec_hash"] != spec.spec_hash:
            raise RiggingError(
                f"run {run_id!r} was started under spec_hash {row['spec_hash']!r} but "
                f"the loaded manifest hashes to {spec.spec_hash!r}; refusing to resume "
                "under a different manifest")

        arguments = pending.get("arguments") or {}
        digest = pending.get("arguments_sha256")
        if digest and digest != _arguments_digest(arguments):
            raise RiggingError(
                f"approval {pending.get('approval_id')} no longer matches the arguments "
                "it was bound to; refusing to resume"
            )

        expires_at = pending.get("expires_at")
        if expires_at is not None and time.time() >= float(expires_at) and approved:
            # Silence is a denial, never an authorisation (ADR-0023, ADR-0029).
            approved, note = False, note or "expired: no answer before the TTL"

        if (
            log.decide_approval(
                run_id,
                str(pending["approval_id"]),
                approved=approved,
                approver=approver,
                note=note,
                tool=str(pending.get("tool") or ""),
            )
            is None
        ):
            raise RiggingError(f"approval {pending.get('approval_id')} was already answered")
    except Exception:
        if created_log:
            log.close()
        raise

    session_id = str(row["session_id"] or "")
    log.append(
        run_id,
        "run_resumed",
        {
            "approval_id": pending.get("approval_id"),
            "approved": approved,
            "approver": approver,
        },
    )
    return _continue_run(
        spec,
        run_id,
        session_id,
        pending,
        approved=approved,
        approver=approver,
        note=note,
        registry=registry,
        client=client,
        log=log,
        owns_log=created_log,
        stream=stream,
        prices=prices,
        cancel=cancel,
    )


def _continue_run(
    spec: AgentSpec,
    run_id: str,
    session_id: str,
    pending: dict[str, Any],
    *,
    approved: bool,
    approver: str,
    note: str,
    registry: Registry | None,
    client: Any,
    log: EventLog,
    owns_log: bool,
    stream: Callable[[ModelDelta], None] | None,
    prices: PriceTable | None,
    cancel: Any = None,
) -> RunResult:
    agent = assemble(spec, registry=registry, client=client, prices=prices, session_id=session_id)
    ctx = RunContext(session_id=session_id, run_id=run_id)
    used_tools = {str(ev["payload"].get("name")) for ev in log.events(run_id, type_="tool_call")}
    root: dict[str, Any] = {"span": None, "ended": False, "finished": False}
    finish, close_and = _run_hooks(agent, log, run_id, root, used_tools, owns_log)

    _attach_subagents(
        agent, spec, log, session_id, run_id, registry=registry, client=client, depth=0
    )

    system = spec.prompt().strip()
    if agent.skills is not None:
        system = f"{system}\n\n{agent.skills.index_block(spec.skills)}".strip()
    messages = log.session_messages(session_id)
    if system and not any(m.role == "system" for m in messages):
        messages.insert(0, Message(role="system", content=system))

    root["span"] = _span(
        agent,
        "invoke_agent",
        {
            "langfuse.observation.type": "agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.system": agent.client.name if hasattr(agent.client, "name") else "openai",
            "gen_ai.request.model": spec.model,
            "gen_ai.agent.name": spec.name,
            "session.id": session_id,
            "rigging.run_id": run_id,
            "rigging.resumed": True,
            "rigging.approval_id": pending.get("approval_id"),
            "rigging.approver": approver,
            **_trace_tags(),
            **_trace_name(),
        },
    )

    if _stop_requested(cancel):
        # The approval was answered, but a stop arrived while the run was parked:
        # the approved side effect must not run now (ADR-0030).
        return _finish_cancelled(
            agent,
            log,
            run_id,
            finish,
            close_and,
            step=_model_steps(log, run_id),
            output="",
            usage=log.usage(run_id),
        )

    try:
        messages.extend(
            _resume_calls(pending, agent, log, run_id, ctx, approved=approved, note=note)
        )
    except _Suspended as suspended:
        return close_and(_pending_result(log, run_id, suspended.pending))

    try:
        return _drive(
            agent=agent,
            spec=spec,
            log=log,
            run_id=run_id,
            ctx=ctx,
            messages=messages,
            usage=log.usage(run_id),
            started=time.perf_counter(),
            first_step=_model_steps(log, run_id) + 1,
            stream=stream,
            root=root,
            used_tools=used_tools,
            finish=finish,
            close_and=close_and,
            cancel=cancel,
        )
    except _Suspended as suspended:
        return close_and(_pending_result(log, run_id, suspended.pending))


def _last_model_calls(log: EventLog, run_id: str) -> list[ToolCall]:
    """The tool calls of the last model response — what a suspended run stopped in."""
    calls: list[ToolCall] = []
    for ev in log.events(run_id, type_="model_response"):
        if ev["payload"].get("final_answer"):
            continue
        calls = [ToolCall(**c) for c in ev["payload"].get("tool_calls", [])]
    return calls


def _logged_approvals(log: EventLog, run_id: str) -> dict[str, tuple[bool, str]]:
    """Blocking approval decisions already in the log, keyed by call id.

    Preparation writes events serially, so the last `tool_call` before an
    `approval_verdict` names the call it decided. Verdicts from `resume_run`
    carry an `approval_id` and belong to the pending call, not to a sibling.
    """
    last_response = 0
    for ev in log.events(run_id, type_="model_response"):
        if not ev["payload"].get("final_answer"):
            last_response = ev["seq"]
    out: dict[str, tuple[bool, str]] = {}
    current: str | None = None
    for ev in log.events(run_id):
        if ev["seq"] <= last_response:
            continue
        payload = ev["payload"]
        if ev["type"] == "tool_call":
            current = payload.get("id")
        elif (ev["type"] == "approval_verdict" and not payload.get("approval_id")
              and current is not None):
            out[str(current)] = (bool(payload.get("approved")),
                                 str(payload.get("note") or ""))
    return out


def _resume_calls(pending: dict[str, Any], agent: Assembled, log: EventLog, run_id: str,
                  ctx: RunContext, *, approved: bool, note: str) -> list[Message]:
    """Finish the interrupted batch: the approved call, then any sibling call.

    Calls that already produced a `tool_result` are skipped, which is the whole
    of "prior tools are not re-executed": the log decides, not the caller. A
    sibling prepared before the suspension has a `tool_call` but no
    `tool_result`; it runs from that prepared state instead of being prepared a
    second time (ADR-0029).
    """
    tools = agent.tool_map()
    answered = {ev["payload"].get("call_id") for ev in log.events(run_id, type_="tool_result")}
    prepared = {ev["payload"].get("id") for ev in log.events(run_id, type_="tool_call")}
    approvals = _logged_approvals(log, run_id)
    out: list[Message] = []
    for call in _last_model_calls(log, run_id):
        if call.id in answered:
            continue
        if call.id == pending.get("call_id"):
            out.append(_execute_resumed_call(call, tools, agent, log, run_id, ctx,
                                             approved=approved, note=note))
        elif call.id in prepared:
            tool = tools.get(call.name)
            if getattr(tool, "side_effecting", False):
                prior_approved, prior_note = approvals.get(
                    call.id, (False, "no recorded approval"))
            else:
                prior_approved, prior_note = True, ""
            out.append(_execute_resumed_call(call, tools, agent, log, run_id, ctx,
                                             approved=prior_approved, note=prior_note))
        else:
            out.append(_execute_call(call, tools, agent, log, run_id, ctx))
    return out


def _execute_resumed_call(call: ToolCall, tools: dict[str, Any], agent: Assembled,
                          log: EventLog, run_id: str, ctx: RunContext, *,
                          approved: bool, note: str) -> Message:
    """Run a call whose preparation is already in the log, without re-preparing.

    `on_tool_call` runs again on purpose: the post-transform arguments are not in
    the log (ADR-0025), so this is how resume recovers what the loop was about to
    execute. The verdict is marked `resumed` and carries the same call id, so the
    log reads as one decision made twice by the same chain.
    """
    tool = tools.get(call.name)
    span = _span(
        agent,
        "execute_tool",
        {
            "langfuse.observation.type": "tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": call.name,
            "rigging.tool.side_effecting": bool(getattr(tool, "side_effecting", False)),
            "rigging.resumed": True,
            **_content(agent.spec, input_value=call.arguments),
        },
    )
    job = _CallJob(call=call, tool=tool, span=span)
    if tool is None:
        return _finish_call(
            job,
            ToolResult.error(
                call, f"unknown tool {call.name!r}; available: {', '.join(sorted(tools))}"
            ),
            agent,
            log,
            run_id,
        )

    verdict, notes = _apply("on_tool_call", agent.guardrails["on_tool_call"], call, tool)
    if isinstance(verdict, Transform):
        job.call = call = verdict.value
    log.append(
        run_id,
        "guardrail_verdict",
        {"hook": "on_tool_call", "tool": call.name, "checks": notes, "resumed": True},
    )

    if isinstance(verdict, Deny):
        result = ToolResult.error(call, f"denied by guardrail: {verdict.reason}", denied=True)
    elif not approved:
        result = ToolResult.error(
            call, f"denied by approval policy: {note or 'denied'}", denied=True
        )
    else:
        result = _run_tool(tool, call, ctx)
    return _finish_call(job, result, agent, log, run_id)
