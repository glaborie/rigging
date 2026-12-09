# ADR-0030: A stop is an event the loop honours between steps

**Status:** Accepted (implemented). Extends ADR-0005 (the log is the source of
truth) and ADR-0023 (the page may drive a run) without repealing either.

## Context

Before this change a run could not be stopped. The levers were:

- **Ctrl-C in the CLI**, which kills the process: the loop never writes
  `run_finished`, the run row stays `running` forever, and a batch exporter that
  is never flushed drops its spans.
- **The budget**, which is a wall (tokens, wall clock, cost) and not a decision:
  by the time it trips, the spend has happened.
- **Closing the browser tab**, which stops the stream and nothing else. The
  several-minute agent keeps running, spending, and writing to the log while the
  person who asked for it watches a closed page.

The page made this concrete: it has a `send` button and no way to take a turn
back. A wrong prompt with `max_steps: 12` is twelve model calls of waiting.

The obvious implementation — a `threading.Event` per run in the service — fails
in four ways that this repo cares about:

1. **Wrong process.** The POST lands in whichever service process accepted the
   connection; the loop may be driving the turn in another. Today the service is
   single-process and the shortcut would work. A worker model, which is the
   obvious next step, silently breaks it.
2. **Second source of truth.** ADR-0005 says the log is the state. A dict of flags
   is state that `harness runs` cannot see, an eval cannot assert on, and a
   replay cannot reproduce.
3. **Lost on restart.** A flag dies with the process; a parked run that outlives
   its process (ADR-0029) would lose the request entirely.
4. **Invisible to the audit trail.** "Why did this refund never happen?" has no
   answer if the reason lived in RAM.

## Decision

A cancellation is a **log event**, and the loop asks the log between steps.

- **`cancel_requested`** is appended once per run, with `{reason, by}`, under
  `BEGIN IMMEDIATE`, and only for a run that is `running` or `pending_approval`.
  Asking twice is accepted and writes nothing; asking a terminal run returns
  `False` — the log cannot cancel the past.
- **The loop asks at step boundaries**, through a duck-typed `Cancellation`
  object (`rigging/cancel.py`): `NullCancellation` (default), `LogCancellation`
  (reads the event once per step, caches `true`), `EventCancellation` (tests).
  The three boundaries are: top of a step, after a model response **before** any
  side effect it asked for, and after each completed tool call in a serial
  batch. Never inside a model call, never inside a tool call.
- **`cancelled` is a new terminal status.** `run_finished` carries
  `{status: "cancelled", reason, step}`; `RunResult.status` gains the value. The
  partial answer is kept in `RunResult.output`, because a stopped run that throws
  away what the model already said is a worse user experience than showing a
  truncated one.
- **`on_output` does not run on a cancelled answer.** With streaming the text has
  already reached the client, so a guardrail transform would be a rewrite of
  something the reader has seen. The root span still ends with
  `rigging.status = cancelled` and exporters still close, so an MLflow or
  Langfuse backend sees the run end like any other.
- **A parked run can be cancelled, and that wins over a later approval.** A stop
  recorded while the run is `pending_approval` makes `resume_run` end the run as
  `cancelled` without writing `approval_verdict` and without executing the tool.
  This is the strongest guarantee in the change: a withdrawn request cannot be
  released hours later by a queued approval. The unanswered approval leaves the
  queue because `project_approvals` only lists runs still `pending_approval`.
- **Three clients, one mechanism.** `POST /api/runs/{id}/cancel` (202, mounted
  only when the runner exists), `harness cancel <run_id>`, and a `stop` button in
  the run header that appears only while the run is live.
- **`EventLog._insert` learns to retry.** Until now a run was written by one
  process with one cached seq. Cancellation makes a second writer routine (the
  request handler appends to a run the loop's thread owns), so a stale cache
  produced `UNIQUE constraint failed: run_events.run_id, run_events.seq`. The
  insert now re-reads `MAX(seq)` and retries on that specific error; the cache
  remains the fast path when nobody else appended in between.

## Consequences

- **The stop is not immediate.** It lands at the next boundary: up to one model
  call and one tool call of latency. A tool that is already running finishes —
  the alternative is a half-applied refund and a log that claims one thing while
  the world has another.
- **`cancelled` is not an error.** Exit code is 1 (the turn did not complete),
  but there is no `error` and no `error` event: `status` says what happened.
  `_finish_reason` maps it to OpenAI's `stop`, so an OpenAI-compatible client
  receives a normal completion with partial content instead of an error frame.
- **Every status enumeration gains a value.** `RunResult`, the CLI summary, the
  web view's pill, `docs/architecture.md` §6, `docs/CONTRACT.md`. This is the same
  price ADR-0029 paid, and it is worth paying once per new terminal state.
- **Child runs are not cancelled.** A subagent runs inside the parent's tool
  call, synchronously; a stop that arrives during that call is honoured when it
  returns. Cascading cancellation into `spawn_*` is a separate design (it needs a
  handle to the child's run), and is left out rather than half-built.
- **The cancel check costs one indexed query per step** until it fires, then
  nothing. `LogCancellation` caches the answer, so a long run pays the first query
  and no more after a hit.
- **A cancelled run is still a run.** It has usage, steps, spans and a cost; an
  eval that filters `status == "ok"` now has one more status to decide about.

## Alternatives rejected

- **Kill the process (or the thread).** Loses exporters, leaves the row
  `running`, and cannot stop a run in another process. This is what the CLI does
  today and it is why the log has orphaned rows.
- **A `threading.Event` in `ChatRunner`.** Works in one process, invisible in the
  log, lost on restart, and wrong the first time the service runs with more than
  one worker.
- **Cancel by writing `run_finished` from the service.** A client would be
  deciding a run's outcome, which is the loop's job (ADR-0007's line for
  approvals, applied to endings). The service records a *request*; the loop ends
  the run.
- **Interrupt the tool in flight.** `_run_tool` is arbitrary Python; there is no
  safe general interruption, and a half-executed side effect is worse than a slow
  stop.
- **A `cancelled` status with no event.** Then `harness runs` would show a stop
  that the log cannot explain, violating hard rule 2 ("if it is not in the log, it
  did not happen").
- **Auto-cancel anything after N minutes.** Turns a decision into a timeout; a
  long run doing useful work would die for being slow.
