# rigging service contract

**Status:** normative · **Version:** 1.1 · **Applies to:** the FastAPI surface in
`rigging/service/` as shipped in v0.9.0

*1.1 adds cancellation (§3.1, §3.2, §4.2, C13–C16; ADR-0030). Everything else is
unchanged, so a 1.0 client keeps working.*

This document is the contract between the harness service and *any* client: the
bundled page, an external chat UI over `/v1`, a script, or a future SPA. It
states what the server guarantees, what the client must do to hold up its end,
and what neither of them owns. Anything not written here is not a guarantee.

The event log is the source of truth ([ADR-0005](adr/0005-event-sourced-sqlite-is-the-source-of-truth.md)).
Every other view — the conversation projection, the escalation queue, the
approval queue, this HTTP surface — is derived from it. When this contract and
the log disagree, the log wins and this document is wrong.

---

## 1. Principles

1. **The server owns state. The client owns presentation.** A client never holds
   authoritative conversation state. History is rebuilt from the log on every
   turn, so a second tab, a reload, or a different process sees the same
   conversation ([ADR-0023](adr/0023-the-web-ui-can-run-an-agent.md)).
2. **The stream is a notification channel, not state.** It replays and it ends;
   it can end early, late, or not at all when a proxy buffers it. A client that
   treats the stream as state is wrong and will show a stale run.
3. **Every write is one event append.** A POST either produces events and a run
   transition, or it fails before doing either. There is no partial write path.
4. **An approval is a decision, never a request.** The client answers a question
   the server already asked. It cannot ask for a tool to run.
5. **Unknown means ignore.** New event types, new payload fields and new
   endpoints are additive. A client MUST ignore what it does not recognise
   rather than failing.

---

## 2. Identity and authority

| Surface | Auth | Notes |
|---|---|---|
| `GET /` | none | Static shell. No run data. |
| `GET /health` | none | `{"status":"ok"}` or `503` when the log is unreadable. Unrate-limited on purpose. |
| `GET /api/*`, `POST /api/*` | `Authorization: Bearer <token>` | 401 otherwise. |
| `GET /v1/*`, `POST /v1/*` | same bearer token | Only mounted when the bridge is enabled ([ADR-0028](adr/0028-a-chat-ui-can-drive-the-agent-over-v1.md)). |

- The token is the **only** authority ([ADR-0021](adr/0021-service-auth-is-a-bearer-token.md)).
  There are no accounts, no roles and no per-user isolation. `approver` on a
  deferred approval is a **self-declared label**, not an identity. The contract
  says so because a client must not present it as an audit identity.
- The token is never placed in a URL, a query string or a log line. The bundled
  page keeps it in `sessionStorage` and re-prompts on 401.
- A non-loopback bind requires a token, and either TLS or an explicit
  plaintext opt-in ([ADR-0021](adr/0021-service-auth-is-a-bearer-token.md)).
  That refusal happens at startup, not per request.
- Default rate limit: **240 requests/minute per client IP**, fixed window. A
  client that sees 429 MUST back off; it MUST NOT retry in a tight loop. The
  limiter is in-process and is a backstop, not a substitute for a proxy.
- Every response carries `Cache-Control: no-store`, `X-Content-Type-Options:
  nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a CSP
  with a per-response nonce.

---

## 3. Resource model

```
session 1 ──< run 1 ──< run_events (seq 1..n)
                 └──< run (parent_run_id)      # subagent child run
```

- **Session** — one conversation. Groups root runs in order. `session_id` is
  stable across turns.
- **Run** — one turn of the agent loop: one prompt in, one outcome out. A
  session of *n* turns is *n* runs.
- **Run event** — an immutable, ordered record of something the loop did or
  decided. `(run_id, seq)` is unique and monotonic per run.
- **Child run** — a subagent's run, carrying `parent_run_id`. It is a separate
  resource: it does **not** appear in the session projection
  (`GET /api/sessions/{id}` returns root runs only) and is fetched by id.

### 3.1 Run status machine

```
 start ──> running ──> ok
              ├──> error
              ├──> denied
              ├──> budget_exhausted
              ├──> cancelled                 (stop honoured at a step boundary)
              └──> pending_approval ──> running   (resume, ADR-0029)
                                          └──> cancelled   (stop while parked)

 start ──> running ──(cancel_requested)──> cancelled   (stop honoured at a step boundary)
```

`pending_approval` is a **parked** state: the process may exit and the run stays
parked. `ok`, `error`, `denied`, `budget_exhausted` and `cancelled` are terminal.
A stop recorded while a run is parked wins over a later approval: the resume is
refused and the tool never runs (§4.2).

### 3.2 Event types (closed set for v1; unknown types are ignored)

```
run_started        input_received     guardrail_verdict   budget_check
model_request      model_response     tool_call           tool_batch
approval_requested approval_pending   approval_verdict    run_resumed
cancel_requested   tool_result        escalation          output_verdict
gateway_error      sse_malformed       error               run_finished
eval_verdict
```

`cancel_requested` is written once, with `{reason, by}`, and never twice for the
same run.

`run_finished` MAY appear more than once: a resumed run closes its first run
segment and its continuation. A client MUST treat the last `run_finished` for a
run as the outcome, and MUST NOT treat the first as final.

### 3.3 Approval lifecycle

Two channels, deliberately different:

| | Live (`page`) | Deferred |
|---|---|---|
| Question | `approval_requested` → `approval_pending` | same events, written before the process may exit |
| Answer by | `POST /api/runs/{run_id}/approval` | `POST /api/approvals/{approval_id}` |
| Who can answer | the process that is blocked, in memory | any holder of the token, later, from any process |
| Timeout | 600 s, then the tool is **denied** | TTL evaluated at resume; expired requests are listed, not hidden |
| Verdict | `approval_verdict` written exactly once by the loop | same, under a write lock |

An approval id is the durable handle. A run id is the live handle. A client that
only has a run id cannot answer an approval after the process restarted — it
must re-read the queue.

---

## 4. Endpoints

All bodies are JSON. All errors are `{"detail": "<string>"}` (FastAPI default)
except `/v1`, which uses an OpenAI-shaped error object.

### 4.1 Read

| Method | Path | Query | Response |
|---|---|---|---|
| `GET` | `/api/config` | — | `{chat: bool, manifest: string\|null, model: string\|null, approvals: "page"\|"auto_deny"\|"scripted"\|"deferred"\|null}` |
| `GET` | `/api/runs` | `limit` 1–100 (default 20) | `{runs: Run[]}` newest first |
| `GET` | `/api/runs/{run_id}` | — | `{run: Run, events: Event[]}` · 404 |
| `GET` | `/api/sessions/{session_id}` | — | `{session_id, turns: [{run, events}]}` root runs oldest first · 404 |
| `GET` | `/api/escalations` | `limit` 1–200 (default 50) | `{escalations: Escalation[]}` newest first |
| `GET` | `/api/approvals` | `limit` 1–200 (default 50) | `{approvals: PendingApproval[]}` newest first |

`/api/config` is the capability handshake: **a client MUST NOT render a composer
when `chat` is false.** Starting a turn against a read-only service is a contract
violation on the client side, not a server error.

### 4.2 Write

```http
POST /api/chat
{"prompt": "...", "session_id": "optional"}
→ 202 {"session_id": "...", "run_id": "..."}
→ 409 {"detail": "a turn is still running for this session — wait for it"}
```

- `prompt` 1..8000 chars, `session_id` optional (omit to start a session).
- **Not idempotent.** One accepted POST is one run. There is no idempotency key.
  The 409 guard only protects *continuations*; a double-submitted first turn
  creates two sessions. **Single-flight is the client's obligation** (§6, C7).
- Returns before the turn finishes. The response is a handle, not a result.

```http
POST /api/runs/{run_id}/approval          # live channel
{"approve": true, "note": "optional, <=500"}
→ 200 {"run_id": "...", "approved": true}
→ 409 {"detail": "no approval is waiting for this run"}
```

```http
POST /api/approvals/{approval_id}         # deferred channel
{"approve": true, "approver": "label", "note": "optional, <=500"}
→ 200 {"run_id": "...", "status": "ok", "approved": true, "output": "..."}
→ 409 {"detail": "no approval is waiting for this id"}
```

```http
POST /api/runs/{run_id}/cancel            # a request, not a kill
{"reason": "optional, <=200", "by": "optional label, <=120"}   # body optional
→ 202 {"run_id": "...", "status": "cancelling"}
→ 404 {"detail": "no such run"}
→ 409 {"detail": "run ... is 'ok'; there is nothing to stop"}
```

- Mounted only when the service can run agents (`GET /api/config.chat`). A
  read-only view has no loop to stop and does not pretend otherwise.
- **`202` means accepted, not stopped.** The loop honours the request at its next
  step boundary: after the model call in flight, or after the tool call in
  flight. A client MUST poll or stream until `run_finished` with
  `status: "cancelled"` — the 202 is not an outcome.
- Idempotent while the run is live: a second POST returns `202` and writes
  nothing. A terminal run returns `409`; cancelling the past is not on offer.
- A parked run (`pending_approval`) can be cancelled; a later
  `POST /api/approvals/{id}` resume then ends `cancelled` without executing the
  tool.

The deferred POST **runs the continuation inside the request**. It can be slow,
it consumes budget, and it returns the run's final output. Clients MUST apply a
longer timeout than for any other call, and MUST NOT retry it on timeout without
first re-reading `GET /api/runs/{run_id}` — the resume may have happened.

### 4.3 Stream

```http
GET /api/runs/{run_id}/stream?idle=20&timeout=600
→ 200 text/event-stream
```

- Emits `retry: 2000` first, then **every event of the run from `seq` 1**,
  then follows the run until it ends.
- Frame shape: default-named events, `data: <Event JSON>\n\n`.
- Terminal frame: `event: end` with
  `data: {"reason": "<reason>"}`, reason ∈
  `run finished` · `idle` · `max_seconds` · `run disappeared`.
  For `run finished` the payload also carries `status`.
- `idle` (default 20 s) ends the stream **while the run is still going**. This
  is normal, not an error: the client reconnects.
- `timeout` (default 600 s) caps one connection's lifetime regardless of
  activity.
- The server does **not** honour `Last-Event-ID`, and `after_seq` is not a query
  parameter. Every (re)connect replays from the first event; dedupe by
  `(run_id, seq)` is the client's job.

### 4.4 OpenAI bridge (optional)

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/v1/models` | One entry whose `id` is the **agent's name**, not the manifest's model id. The picker means "this agent". |
| `POST` | `/v1/chat/completions` | One turn, `stream` honoured, conversation keyed by the `x-conversation-id` header. |

Error mapping: `404 model_not_found` · `400 invalid_request` · `409
turn_in_progress` · `502 run_failed`. Error bodies are constants looked up by
code; internal exception text is never echoed.

**No approvals on this path.** A consequential tool that would block is denied.
A client that needs approvals uses `/api/chat`, not `/v1`.

---

## 5. Shapes

```ts
type RunStatus = "running" | "ok" | "error" | "denied" | "budget_exhausted" | "pending_approval";

type Run = {
  run_id: string;
  session_id: string | null;
  started_at: number;            // epoch seconds
  finished_at: number | null;    // null while running
  status: RunStatus;
  spec_hash: string | null;
  model: string | null;
  parent_run_id: string | null;  // non-null for a subagent child
  title: string | null;          // session title
};

type Event = {
  seq: number;                   // monotonic per run, gap-free
  ts: number;                    // epoch seconds
  type: EventType;               // closed set above; ignore unknowns
  payload: Record<string, unknown>;  // already redacted at write (ADR-0027)
  span_id: string | null;        // OTel join key
};

type PendingApproval = {
  approval_id: string;
  run_id: string;
  session_id: string | null;
  session_title: string | null;
  call_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  reason: string;
  created_at: number;
  age_s: number;                 // server-computed, monotonic-safe
  expires_at: number | null;
  expired: boolean;              // listed, not hidden
};
```

`payload` is open by event type. It is redacted on write, so a client must not
try to "unredact" and must not assume a field that exists in one run exists in
another.

---

## 6. Ownership matrix

| Thing | Owner | Consequence if the other side assumes it |
|---|---|---|
| Run status | server | Client derives status from the stream → shows `running` forever after an `idle` end. |
| Event order | server | Client sorts by timestamp → ties reorder; must sort by `seq`. |
| Conversation history | server (rebuilt per turn) | Client sends history back → duplicated turns. `/api/chat` takes one prompt only. |
| Approval validity | server | Client caches an `approval_pending` and re-POSTs → 409. |
| Model / manifest choice | server | Client hardcodes a model id → breaks when the manifest changes. |
| Draft text, focus, scroll | client | — |
| Token storage | client | Token in a URL → leaks via Referer and logs. |
| Reconnect policy | client | Server closes on idle by design. |
| Single-flight of a turn | client | Double submit → two runs, or two sessions on the first turn. |

---

## 7. Client algorithm (normative)

```
startTurn(prompt):
  if inFlight: return                    # C7
  r = POST /api/chat {prompt, session_id?}
  if 409: surface "turn in progress"; refresh via GET /api/sessions/{id}; return
  inFlight = true; lastSeq = 0
  openStream(r.run_id)

openStream(runId):
  every 2s (retry hint), or on close:
    GET /api/runs/{runId}/stream
    on each frame: if seq <= lastSeq skip else lastSeq = seq; apply(event)
    on event: end:
      if reason == "idle" and run is still running → reconnect
      else reconcile()                    # C4

reconcile():
  {run, events} = GET /api/runs/{runId}
  if run.status != expected: render run.status
  lastSeq = max(lastSeq, max(events.seq))
```

Applying an `approval_pending` event means: show the approval, then answer on the
channel that matches the run's `approvals` mode from `/api/config`. The live
channel posts to the run; the deferred channel posts to the approval id.

---

## 8. Invariants (conformance)

Each invariant is testable and each MUST have a test. `test_service.py`,
`test_service_chat.py`, `test_service_browser.py`, `test_openai_api.py` and
`test_approval_lifecycle.py` are the current coverage; audit before claiming a
green contract.

| # | Invariant |
|---|---|
| C1 | `seq` is gap-free and increasing per run; two clients see identical order. |
| C2 | A stream replays every event from seq 1 on every connect, including after reconnect. |
| C3 | An `idle` end can occur while the run is still `running`. |
| C4 | `GET /api/runs/{id}` returns a status consistent with the last `run_finished`. |
| C5 | `POST /api/chat` against a session with an in-flight turn returns 409 and creates no run. |
| C6 | Answering an approval twice returns 409 the second time, and writes one `approval_verdict`. |
| C7 | A double-submitted first turn creates two sessions — documented, and mitigated client-side only. |
| C8 | A deferred approval whose process died is still listed by `GET /api/approvals` and answerable by id. |
| C9 | `expired: true` is listed, and answering an expired approval is decided by TTL at resume, not by hiding. |
| C10 | `/api/config.chat == false` means no composer and both POST routes absent. |
| C11 | `/v1/chat/completions` never blocks on an approval; consequential calls are denied, not executed. |
| C12 | No payload contains unredacted PII; the redaction happens before the append, not in the read path. |
| C13 | `cancel_requested` is written at most once per run, and never for a terminal run. |
| C14 | A cancelled run executes no tool call that had not already started; no `tool_result` is written for a skipped call. |
| C15 | A stop recorded while the run is `pending_approval` makes the later approval resume `cancelled`, with no `approval_verdict` and no `tool_result`. |
| C16 | A cancelled run still closes: one `run_finished` with `status: "cancelled"`, and the run row agrees with it. |

---

## 9. Deliberate absences (v1)

Stated so nobody builds against them:

- **No interruption inside a step.** A stop lands at the next boundary; a model
  call or tool call already in flight completes. There is no partial-tool
  rollback and no way to abort a streaming completion mid-token.
- **No cascade to child runs.** A subagent runs inside its parent's tool call;
  the stop is honoured when that call returns.
- **A cancelled run is still charged.** Usage and cost up to the stop are real
  and appear in the run row and in `run_finished`.
- **No idempotency key** on writes. Retrying a POST is unsafe by design.
- **No pagination on events.** A run's event list is returned whole. Fine at
  hundreds of events; wrong at tens of thousands.
- **No `Last-Event-ID` support.** Reconnect replays everything.
- **No accounts, no tenancy.** One token, one workspace. Multi-tenancy is a
  different product.
- **No backpressure on the stream.** A slow client reads slowly; the tail polls
  the log at a fixed interval.
- **Single process.** Live approvals live in the process's memory. Running two
  workers means a POST can hit a process that does not hold the pending slot —
  use the deferred channel for any multi-worker deployment.
- **No event compaction.** The log grows without bound.

---

## 10. Compatibility

- **Additive is minor.** New event types, new payload keys, new endpoints: clients
  already ignore them. No version bump.
- **A removed field, a changed status name, a changed error code or a changed
  frame shape is breaking.** New path major (`/api/v2`) or a new header
  negotiated explicitly — never a silent change.
- The `Event.type` union is closed for v1 in the sense that *the server* will not
  rename a type. Clients must still treat the set as open.
- This document is normative for the surface, not for the loop. Loop semantics
  live in the ADRs.

---

## 11. Why this document exists

The assessment said the gap is *fullstack thinking*: data flow, contracts,
ownership across the boundary. A list of endpoints is not a contract — it is an
inventory. What closes that gap is the part a client developer would have got
wrong: that the stream ends while the run is alive, that a double submit forks
the conversation, that an approval id outlives the process but a run id does not,
that history is server-owned so the client must not send it back, and that
cancellation is simply absent.

Every one of those is a decision, and every decision is written down here with
its consequence.
