# Changelog

## 1.3.3 - 2026-12-17

### Changed

- **Incremental `SessionSummary` cache in `SQLiteEventStore`**: the store keeps a bounded in-memory LRU of at most 64 `SessionSummary` objects and folds new batches into the cached summary instead of re-reading and re-serializing `session_meta.summary_json` on every commit. `SessionSummary.feed(events)` now returns whether substantive summary state changed (advancing `last_seq`/`last_turn` alone does not count).
- **No more full-summary rewrites for summary-neutral events**: `STEP_START`, `ASSISTANT_MESSAGE`, `TOOL_CALL`, `TOOL_RESULT` (without lock/approval effects), `STEP_END`, and `COMPACTION` advance the cached `last_seq`/`last_turn` in memory without rewriting `session_meta.summary_json`. Summary-changing events (`INPUT_ACCEPTED`, `TURN_START`, `TURN_END`, `FINAL_MESSAGE`, approval/lock/delivery events, `USER_MESSAGE` pending changes) still write back in the same transaction, so external readers such as Nika's direct `session_meta.summary_json` `open_turns` query keep working.
- **Self-healing catch-up**: `_load_summary_locked` compares the cached or persisted `last_seq` against `SELECT MAX(seq)` and feeds the tail events; a missing, corrupt, or reverted `session_meta.summary_json` is rebuilt from the event log, so a new connection, restart, or out-of-band writer always converges to the same `SessionSummary.from_events` fold.
- **Independent summary snapshots**: `SessionAttach.summary` and `load_session_state()` return a copy of the cached summary so later commits never mutate a snapshot handed to callers.
- Cache entries are dropped on `delete_session` and `close`.
- Optional `SQLiteEventStore(..., synchronous="FULL" | "NORMAL")` constructor argument (default `"FULL"`, unchanged). `"NORMAL"` skips the extra WAL fsync per commit for callers that opt into WAL crash-durability without power-loss tail guarantees; other values raise `ValueError`.

### Migration notes

- `API_VERSION` is now `"1.3.3"`; Event Schema remains `1.1`.
- `SessionSummary.feed()` now returns `bool` instead of `None`; existing callers that ignore the return value are unaffected.
- `session_meta.summary_json` may lag behind `session_events` when only summary-neutral events were appended; readers must treat it as a cache of the fold (the store's catch-up path and `SessionSummary.from_events` always agree).

## 1.3.2 - 2026-12-13

### Added

- **Streamable HTTP MCP (`McpHttpRuntime`)**: `ToolConfig` and `[[tools]]` now accept `driver = "mcp_http"` with `url`, optional `headers`, and optional `artifact_dir` (`command` remains optional for backwards compatibility). `McpHttpRuntime` speaks JSON-RPC 2.0 over HTTP POST (`initialize`, `notifications/initialized`, `tools/list`, `tools/call`, `notifications/cancelled`), decodes both plain JSON and `text/event-stream` (`data:`) responses by request `id`, negotiates MCP protocol versions (`2025-03-26` / `2025-06-18` / `2024-11-05`), and forwards `Mcp-Session-Id` across requests.
- **MCP image content blocks**: `McpStdioRuntime` and `McpHttpRuntime` decode `{"type": "image"}` blocks from base64 into `artifact_dir` and append `[image saved to <path>]` to `Completed.content`, or return `[image content omitted: mime=...]` when no artifact directory is configured (never crashing on malformed payloads).

### Migration notes

- `API_VERSION` is now `"1.3.2"`; Event Schema remains `1.1`.
- MCP Tool results containing `image` blocks now succeed instead of returning an `Unsupported MCP Tool content block` error. Unsupported block types (such as `audio`) still return `is_error=True`.
- `McpHttpRuntime` is exported from `nextloop`.


## 1.3.0 - 2026-12-09

### Changed

- **Prefix-cache-aligned Compaction**: Compaction requests now replay the session's System Prompt, Tool catalog, and Conversation verbatim and append `loop.compaction_prompt` as a trailing user message instead of replacing the System Prompt and dropping Tools. `DEFAULT_COMPACTION_PROMPT` instructs the model to output only the summary without calling Tools, and `driver` continues to use only the returned summary text. Combined with `compaction_parameters` defaulting to `{}` (inheriting inference parameters), warm Provider prefix caches stay reusable across Compaction.
- **Anthropic prompt caching**: `AnthropicProvider` now sends explicit `cache_control: {"type": "ephemeral"}` breakpoints on `system` (covering Tool definitions and System Prompt) and the last three user-role messages (or on the last Tool when `system` is empty), enabling Anthropic Prompt Caching instead of only reading cache usage fields.

### Verified

- 1,001 offline tests (1 shared-Store skip), property/mutation suites, and the zero-dependency formal model checker (10 historical-bug mutations killed).
- The 10,505-Event parity benchmark, Turn and long-session benchmarks, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation with stdio Worker CLI checks all passed.
- Event Schema remains 1.1 and all 108 root exports are preserved.

## 1.2.0 - 2026-12-04

### Added

- **Executable formal verification**: `formal/INVARIANTS.md` catalogs 21 core runtime invariants, and `formal/model_check.py` runs an exhaustive zero-dependency BFS over the bounded Event-log state machine (56,985 reachable states / 60,059 transitions), directly exercising production `nextloop.events` folds and killing 10 injected historical-bug mutations with minimal counterexample traces.
- **Property & differential testing**: `tests/properties/` turns all 12 historical bug classes into generative, crash-interleaving, Store-parity, and boundary properties (plus an optional `hypothesis` extra: `pip install -e ".[property]"`), with 5 real-module mutation checks in `test_property_mutations.py`.
- **Zero-boilerplate Tool DX**: `@tool` / `ToolRegistry.tool()` / `ToolRegistry.from_callables()` infer JSON Schema from Python type hints (`Annotated` descriptions, `Literal` enums, optional defaults, duck-typed Pydantic `model_json_schema`), inject `ToolContext`, and offload sync handlers to worker threads. `ToolCall.create(name, **kwargs)` serializes arguments safely even when an argument is named `name`.
- **Composable policy wrappers**: `EventStoreWrapper` (Liskov-safe forwarding that never bypasses subclass hooks), `ToolRuntimeWrapper`, and `FilteredToolRuntime` (dynamic catalog filtering with explicit rejection reasons). `CompositeToolRuntime` now refreshes non-stdio catalogs dynamically instead of freezing injected policies.
- **Worker SDK & functional providers**: `nextloop.worker.serve_stdio(registry)` serves a `ToolRegistry` over `nextloop.stdio/v1` with per-call cancellation; `provider_from_callable(fn)` adapts a sync/async function into a `ModelProvider`.
- **Ergonomic Harness & Turn results**: `Harness.create(...)` and `async with Harness(...)` for dependency-managed construction without TOML; `Harness.retry_operation` accepts `parameters=` and `continue_turn=True`; `TurnOutcome` exposes `content`, `reason`, and `approval_id` (including on idempotent replay).
- **Public WorkingContext helpers & CLI polish**: `make_working_context_message` / `make_clear_working_context_message` exported from `nextloop` and `nextloop.events`; `nextloop tools list/call` uses the full assembled runtime (including `skill_view` and `read_tool_result`); `nextloop smoke` prints the final answer content and accepts `--session-id`.
- Added per-call LLM parameter configuration (`temperature`, `top_p`, `top_k`, `max_tokens`, `max_completion_tokens`, `stop`, `seed`, penalties, and vendor-specific passthrough keys) via `[loop.parameters]`, `LoopConfig.parameters`, `CandidateRequest.parameters`, and `parameters=` on `Harness.run()` / `Harness.resume()`, layered over `[provider.default_parameters]`. Setting a key to `None` in Python removes it for that call.
- Added `[loop.compaction_parameters]` / `LoopConfig.compaction_parameters` to override model parameters for Compaction calls independently of inference.

### Changed

- **Performance (measured on macOS arm64, Python 3.11)**:
  - Turn-local incremental `ProjectionState` replaces per-Step whole-surface re-projection with O(1)-per-Event folding and pre-encoded canonical byte segments (byte-for-byte parity verified).
  - SQLite Tool Steps coalesce write transactions from 6 to 3 while preserving all durability barriers; `busy_timeout` is set once per connection; same-batch commits share one timestamp.
  - Stores maintain an O(1) `SessionSummary` inside append transactions; `attach_session_writer` performs dedup/Approval/conflict checks, epoch fencing, and initial Turn commit in one database round trip.
  - Memory Store freezes payloads on write for zero-copy reads; `query_history` reads bounded Turn ranges via `session_events_turn_idx` (6,300-Event latest-Turn query: **36.1ms → 0.26ms Memory**, **22.8ms → 0.27ms SQLite**).
  - OpenAI, Anthropic, and `PreviewChannel` accumulate stream fragments in O(L) lists; UTF-8 paging (`result_page`, `read_tool_result`, preview truncation) slices raw bytes without decode/re-encode round trips; `ToolSpec` caches compiled JSON Schema validators; stdio runtimes index specs by name.
  - 100/400-Step Turns: Memory **48.5ms → ~26ms** / **541.3ms → ~106ms**; SQLite **215.3ms → ~111–131ms** / **1,938.7ms → ~561ms**. 10,505-Event incremental Trace projection: **48.5ms → 18.2ms**.
- **Runtime semantics & providers**:
  - Heartbeat/lease loss returns `TurnOutcome(status=CANCELLED, error="writer_lease_lost")` without writing terminal facts under a dead lease.
  - `AgentLoop.retry_operation(..., continue_turn=True)` resumes `TurnDriver` after successful reconciliation so the model finishes the task.
  - Parallel Tool batches use a semaphore-bounded rolling pool instead of chunked `gather`, preserving model-order results, full initial-window dispatch, and barrier truncation.
  - `LoopConfig.compaction_prompt` defaults to `DEFAULT_COMPACTION_PROMPT` so Compaction works out of the box (explicit `""` still disables it).
  - `LoopConfig` validates structural invariants (`max_parallel_tools > 0`, nonnegative budgets, `full_max_bytes >= tool_result_bytes`) at construction.
  - `OpenAIProvider` sends `stream_options={"include_usage": True}` by default; both Providers emit `{"channel": "reasoning"}` preview deltas and honor HTTP `Retry-After`; `AnthropicProvider` maps cache read/creation tokens to `cached_input_tokens` and accepts `anthropic_version=`.
  - `Harness.run`/`resume`/`retry_operation` load stdio/MCP catalogs once on first use so models see worker schemas without re-running full `check()` per turn; direct `StdioDriver`/`McpStdioRuntime` calls still start lazily on first `execute()`.

- **Codebase reduction**: consolidated cross-test fixtures into `tests/helpers.py`, merged fragmented test files by domain (preserving all test cases and assertions), deduplicated Provider/Store/stdio boilerplate, and replaced 3,084 lines of checked-in raw eval JSON with a summarized Markdown report (raw dumps now go to `.local/eval/`).
- Removed implicit model parameter defaults from built-in Providers: `AnthropicProvider` no longer injects a fallback `max_tokens` (previously 4096), matching `OpenAIProvider`. Both Providers now default to empty parameters so the Loop stays clean and callers opt in explicitly. Note: Anthropic's API requires `max_tokens`, so Anthropic callers must set it explicitly via `default_parameters` or `parameters`. Documented provider default behavior and per-workload recommendations.
- Parameter values pass through verbatim using native Provider names (no local range validation, JSON error-body guessing, or field renaming); only runtime-owned structural keys (`model`, `messages`, `stream`, `tools`, `system`) are rejected locally. Provider HTTP 400/422 error bodies pass through directly in a non-retryable `ProviderError` and fail the Turn without retrying.

### Fixed

- **CE-1 (high)**: multi-Tool approval resume crashing after partial dispatch no longer deadlocks the Session (`run()` and `resume()` both rejected). Recovery closes dispatched calls as `UncertainHanging` and undispatched granted siblings as `Skipped`.
- **CE-2 (high)**: shared resource locks are holder-tracked per `operation_id`; reconciling one holder no longer releases a resource still held by another uncertain operation.
- **CE-3..CE-9**: `max_parallel_tools <= 0` fails at config construction instead of silently dropping Tool Results; SQLite tail duplicate `event_id` raises `InvariantViolation` matching Memory; `SessionExecution.append_locked` never rewinds `seq` on idempotent replay; `TraceProjector.seed()` ignores events at or below its watermark; post-Compaction capacity checks include in-flight inbox steers; Approval expiry is re-evaluated inside atomic checked-attach.
- **Parallel batch orphan drain**: when one parallel Tool raises an unexpected runtime exception, `BatchExecutor` now cancels and drains in-flight sibling tasks before propagating, so background Tools never keep executing after the Turn aborts or during recovery.

### Verified

- 998 offline tests (plus 1 `flaky` scheduling test), 9 property/mutation modules, and the zero-dependency formal model checker (56,985 states / 60,059 transitions, 10 historical-bug mutations killed).
- Python 3.11–3.14 CI, the 10,505-Event parity benchmark, Turn/long-session benchmarks, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation with stdio Worker CLI checks all passed.
- Event Schema remains 1.1 (v1.0 fixtures upcast read-only without byte changes); all 101 original root exports are preserved (108 total with 7 additive DX exports).

## 1.1.0rc1 - 2026-11-13

### Changed

- Collected ProjectionFacts in one pure pass, including rejected batches, approval anchors, Pending inputs, and WorkingContext. The pure message projection and cross-Store parity are preserved.
- Batched SQLite Event inserts with `executemany` and merged writer/tail-sequence queries. Checked-attach and initial Turn events now commit atomically without changing writer fencing or Event Schema 1.1.
- Batched Preview and Observing queue work to reduce overhead. Event order, per-record errors, deletion filtering, and close behavior are preserved.
- Cached immutable CandidateRequest canonical bytes, Memory Event-ID indexes, and up to 128 JSON Schema validators.

### Fixed

- Prevented concurrent same-owner resume calls from fencing active Turns through atomic checked-attach and history-derived Turn numbering.
- Preserved FaultInjectingEventStore append counting for initial events, recovery outcomes, and approval dispatch windows.
- Avoided Preview close-time event loss and prevented deleted Sessions from being exported during slow exporter cleanup.
- Preserved delivery-only Outbox tails, open-Turn Model/Tool Traces, and continuous-prefix cursor behavior.

### Verified

- 435 offline tests plus stage-specific Projection, SQLite, Preview, Observing, and Tool admission benchmarks.
- SQLite 400-Step Turn time fell from 3.379s to about 1.9–2.1s. Publishing 20,000 Preview events fell from 0.303s to about 0.053–0.062s, with no lost events.
- Python 3.11–3.14 CI, the 10,505-event parity benchmark, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation all passed.
- Independent Standards / Spec / Risk review closed the regressions. Event Schema remains 1.1 and the import contract remains at 101 root exports.

## 1.1.0 - 2026-11-13

### Changed

- Unified Turn startup and terminal handling through `ExecutionFrame` and `TurnFinalizer`. A commit lock arbitrates success, failure, cancellation, blocked execution, and approval suspension.
- Harness now delegates stable-input runs, approval resume, reconciliation, Pending Inputs, resource locks, recovery, and EventStore deletion. Caller-owned dependencies remain caller-owned.
- SQLite async operations use worker threads, bounded lock backoff, and consistent read snapshots. Optional point-read and tail-sequence capabilities keep third-party Store fallbacks.
- Provider-owned HTTP clients are reused across calls. Ownership is explicit and close is idempotent.
- Conversation Projection stays on the pure fold because the incremental implementation missed the required 100-Step performance threshold on both built-in Stores.

### Fixed

- Pending Input ordering and consumption-based replay no longer duplicate completed Tool effects or lose reopened inputs.
- Reconciliation closes its Step on success and budget failure without running over-budget Tools or leaking Preview workers.
- Atomic checked-attach validates approval and reconciliation history before advancing writer epochs. Late invalid calls can no longer fence active Turns.
- Outbox cursors advance only through the continuously closed prefix. Open-Turn Model and Tool Traces are preserved, delivery-only tails are skipped, and duplicate fallback reads are avoided.
- Provider-initiated cancellation returns `TurnOutcome.CANCELLED`; caller task cancellation still propagates `CancelledError` after protected cleanup.
- SQLite deletion, point reads, and large appends preserve event-loop availability and correct tombstone/snapshot semantics.

### Verified

- 432 offline tests plus dedicated race, finalization, Harness delegation, Store capability, SQLite safety, and Outbox continuous-prefix regressions.
- Python 3.11–3.14 CI, the 10,505-event parity benchmark, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation.
- Independent Standards / Spec / Risk review with regression closure. Event Schema remains 1.1 and the frozen import contract remains at 101 root exports.

## 1.0.0 - 2026-11-11

### Release contract

- Freezes the verified public runtime contracts, 101 root exports, and core/extras import paths across Python 3.11–3.14.
- ADR-0011 records the DeepSeek live Provider gate: text, Tool Calling, Preview, usage, Delivery, Outbox export, and Session deletion all pass.
- Official OpenAI and Anthropic hosted API acceptance is not claimed. Their recorded SSE scenarios are Adapter evidence only.

### Verified

- 384 offline tests plus the complete Store, ToolRuntime, DeliveryOwner, recovery, takeover, negative-conformance, and deletion fault matrices.
- Python 3.11–3.14 CI, the 10,505-event parity benchmark, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation.
- Independent Standards / Spec / Risk review and clean archive packaging. A subsequent public PyPI installation with a real SQLite Turn, Outbox export, and reentrant deletion is a required post-publication closure step.

## 0.9.0 - 2026-11-11

### Added

- Added idempotent `EventStore.delete_session()` and `SessionDeletedError`. Persistent deleting/deleted tombstones block reads, writers, leases, and Session recreation.
- Added reentrant cleanup for Events, Compaction, writer/lease state, TraceProjector state, live Exporter queues, and Outbox state. Unrelated Sessions are preserved.
- Added SQLite `secure_delete`, WAL truncation, and VACUUM, verified with raw DB/WAL/SHM/rollback-journal canaries in WAL and DELETE journal modes.
- Added public Store deletion conformance and decorator delegation. The root API now exports 101 frozen names.

### Changed

- EventStore implementations and decorators must implement or delegate `delete_session()`. Tombstone tables are created lazily so historical 1.0/1.1 SQLite fixtures remain byte-identical after read-only upcasting.
- Outbox attempts, cursor advances, and gaps now validate the current owner token in the same write transaction, preventing an in-flight export from resurrecting deleted state.
- SQLite surface/recovery reads use a consistent snapshot for tombstone validation and Event selection.

### Verified

- 384 offline tests, ruff, format check, strict mypy, wheel/sdist builds, Twine, and clean wheel installation.
- Python 3.11 and 3.14 clean-environment verification plus the 10,505-event parity benchmark.
- Live DeepSeek Tool/Preview/Delivery smoke and independent Standards / Spec / Risk review with regression closure.

## 0.8.0 - 2026-11-11

### Added

- Added caller-driven `SQLiteOutbox` with durable per-Session cursors, export attempts, and auditable gaps. Closed Turns replay without starting AgentLoop recovery.
- Added stable OTel-compatible 128-bit Trace IDs and 64-bit Span IDs for replayed records. An OTel Exporter is not included.
- Added stable `EventStore.session_ids()` enumeration for caller-driven export, including decorator delegation and a third-party migration contract.
- Added owner-token export locks with heartbeat renewal, bounded acquisition, expiry takeover, and concurrent old-schema migration.

### Changed

- `SQLiteOutbox.delete_session()` clears Outbox cursors, attempts, gaps, and locks; whole-Session Event deletion remains in 0.9.
- Export acknowledgement advances its own cursor in a separate transaction and never consumes an Event writer epoch. Ack-before-cursor crashes can replay; post-cursor crashes do not.

### Fixed

- Long Exporter calls retain ownership instead of allowing premature takeover and duplicate export.
- Heartbeat failure still releases an owned lock; stale owners cannot renew or delete a successor's lock.
- Export timeout paths preserve bounded attempts/gaps, and lock-acquisition timeout retains the original SQLite error as its cause.

### Verified

- 373 offline tests, ruff, format check, strict mypy, wheel/sdist builds, Twine, and a clean wheel-installed Turn.
- Python 3.11 and 3.14 clean-environment verification plus the 10,505-event parity benchmark.
- Live DeepSeek Tool/Preview/Delivery smoke and independent Standards / Spec / Risk review with regression closure.

## 0.7.0 - 2026-11-11

### Added

- Added optional `owner_id` / `lease_seconds` on Memory and SQLite Stores. The same owner can restart immediately; another owner needs expiry or forced takeover. Unconfigured Stores keep legacy behavior.
- Added independent heartbeat renewal during long Tools, `recover(force=True)`, and owner/lease configuration in Harness.
- Added `steer_result()` with structured accepted, session_missing, not_writer, turn_closed, queue_full, invalid_input, and approval_pending outcomes. `steer()` keeps its bool behavior and legacy empty-ID errors.
- Added lease-aware cancellation, bounded Pending inboxes, and spawn-based same-host multiprocess evidence.

### Fixed

- Legacy takeover now fences the previous lease owner through both global epoch and owner/expiry checks.
- Operational heartbeat failures cancel execution without fabricating cancellation facts; late results remain uncertain.
- Concurrent SQLite initialization uses a write transaction and bounded WAL lock backoff; renewal is atomic and rejects zero-row updates.
- Lease tables are created only when leasing is enabled, preserving raw historical database bytes.

### Verified

- 357 offline tests, ruff, format check, strict mypy, wheel/sdist builds, Twine, and a clean wheel-installed Turn.
- Python 3.11 and 3.14 clean-environment verification plus the 10,505-event parity benchmark.
- Twenty consecutive spawn-based multiprocess contention runs and live DeepSeek Tool/Preview/Delivery smoke.
- Independent Standards / Spec / Risk review and incremental closure of all reported counterexamples.

## 0.6.0 - 2026-11-11

### Breaking changes

- `ToolEffect` now defaults to `NON_IDEMPOTENT`. After a crash, timeout, or cancellation, side-effecting Tools without explicit resources use their Tool name as an uncertainty lock. Normal parallel scheduling is unchanged. Declare `READ_ONLY` or `IDEMPOTENT` to opt out; `nextloop check` warns when `effect` is unset.
- New Events use Schema 1.1. Version 0.5.0 and earlier cannot read them. Version 0.6 reads 1.0 through pure, read-only upcasting; idempotent append still compares the original stored payload.

### Added

- Persistent `operation_id` across Tool Intent, dispatch, ToolContext, results, recovery, stdio, MCP, and traces.
- Explicit resource-lock query/release and `retry_operation` Reconciliation Results for READ_ONLY and IDEMPOTENT operations.
- Approval policies with atomic Intent/request commit, whole-batch decisions, new-Turn resume, origin coordinates, lazy expiry, cancellation, and concurrent revalidation.
- Compaction `source_seqs` lineage and unresolved Tool Intent protection.
- Real 1.0 SQLite upcasting fixtures, approval/retry failure regressions, and operation metadata on stdio/MCP.

### Verified

- 341 offline tests, ruff, format check, strict mypy, wheel/sdist builds, Twine, and a clean wheel-installed Turn.
- Python 3.11 and 3.14 clean-environment verification plus the 10,505-event parity benchmark.
- Live DeepSeek Tool Call, Preview, usage, and Delivery smoke.
- Independent Standards / Spec / Risk review and incremental closure of all reported counterexamples.

## 0.5.0 - 2026-11-11

### Added

- Added deterministic Store, ToolRuntime, and DeliveryOwner fault injectors in `nextloop.testing`, covering before/after side-effect windows and process-crash simulation.
- Added a full append fault matrix on Memory and SQLite, plus parallel partial completion, late Tool results, Compaction, and writer takeover.
- Added deliberately broken Stores and public negative conformance checks for writer fencing, duplicate Event IDs, and incorrect Surface reads.
- Added a 10,505-event benchmark for Memory/SQLite Conversation parity, Model/Tool Trace parity, incremental/whole-history parity, and required-content canaries.
- Froze root and module re-export contracts. Added Python 3.14 CI, architecture and glossary documentation, CONTRIBUTING, and SECURITY.

### Changed

- EventStore implementations must provide `check_writer(session_id, writer_epoch)` and reject stale epochs. See the migration rule in `docs/design/loop-interface.md`; no default no-op is allowed.
- Initial and explicit steer IDs must be non-empty. Identical retries are idempotent; reusing an ID with different content raises `InvariantViolation` before acceptance.
- Recovered Pending Input is committed as USER_MESSAGE at the next Step boundary, and accepted-input identity is retained independently of Surface Compaction.

### Fixed

- A writer that is paused after TOOL_CALL commitment can no longer dispatch its Tool after another writer takes over.
- Recovered steer no longer remains Pending forever after being shown to a Provider.
- Same-ID content conflicts and empty IDs can no longer silently discard accepted input; Compaction no longer bypasses conflict checks.

### Verified

- 299 offline tests, ruff, format check, strict mypy, wheel/sdist builds, Twine, and a clean wheel-installed Turn.
- Python 3.11 and 3.14 clean-environment verification plus the 10,505-event parity benchmark.
- Live DeepSeek Tool Call, Preview, usage, and Delivery smoke.
- Independent Standards / Spec / Risk review and incremental closure of all reported counterexamples.

## 0.5.0rc2 - 2026-11-11

### Fixed

- Accepted inputs are recovered as a pure log projection by `input_id`, preventing acknowledged input from disappearing after process crashes.
- INPUT_ACCEPTED remains available in Memory/SQLite surface reads and Turn-private snapshots without duplicating USER_MESSAGE content.
- Pending historical inputs precede new Turn input, while consumed inputs and repeated recovery remain deduplicated.
- `AgentLoop.pending_inputs` exposes accepted-but-unconsumed inputs with their original seq, Turn, and content.

### Changed

- README now documents guarantee boundaries, Pending Input, adapter extension points, and deterministic scheduling/state folding instead of Deterministic ReAct.
- Harness and context documentation describe stable `input_id` retry semantics and the new Pending query interface.

## 0.5.0rc1 - 2026-11-10

### Added

- Added optional Turn-local Step, Provider-attempt, Tool-call, token, and deadline budgets with structured terminal reasons and fail-closed usage handling.
- Added Provider, EventStore, DeliveryOwner, and ToolRuntime injection on Harness, explicit dependency ownership, and optional Exporter `flush()` / `close()` lifecycle.
- Added `PREVIEW`, `PAGED`, and `FULL` Tool Result policies with durable full outcomes, UTF-8-safe projections, and committed-result read-back through `read_tool_result`.
- Added optional transient Provider previews with OpenAI/Anthropic deltas, legacy-Provider snapshots, bounded queues, RESET recovery, and committed assistant resolution.
- Added MCP stdio runtime with `2025-06-18` initialization, paginated catalogs, ordinary Tool Calls, requestId cancellation, structured results, and crash uncertainty.
- Added Turn-private Surface snapshots and public `nextloop.testing.check_event_store()` for third-party Stores.

### Fixed

- Recovery pairs Tool calls by `(step, call_id)`, skips rejected batches, and no longer duplicates parallel Tool results or misclassifies finalization cancellation.
- Delivery waits now honor Turn deadlines, returning `DELIVERY_UNKNOWN` while preserving the committed final for idempotent recovery.
- Invalid Provider usage can no longer reduce budgets or bypass token limits; synchronous Tool timeout configuration now fails at registration unless the handler is async.
- Preview overflow preserves the latest recoverable snapshot and control state, synchronous sinks run off the event loop, and worker shutdown drains bounded output.
- Stdio and MCP share one lifecycle for lazy startup, request identity, cancellation, timeout, uncertain outcomes, and protected process cleanup without replay.
- Malformed MCP handshakes and schemas become structured protocol errors; UTF-8 result pages always advance; Memory Store commits stage before becoming visible.

### Verified

- 185 offline tests, ruff, strict mypy, wheel/sdist builds, twine checks, and clean wheel installation.
- Python/Rust/C++ worker conformance, real MCP subprocess scenarios, and live DeepSeek text + Preview + usage and Tool Call + Delivery smoke.

## 0.4.0rc1 - 2026-11-09

### Added

- Added committed-event observability with immutable ModelCallTrace, ToolCallTrace, and TurnTrace DTOs, including nested calls, usage, results, timing, and recovery markers.
- Added ObservingEventStore with bounded async export, sync/async Exporters, JSONL StdoutExporter, duplicate suppression, and bounded close with degraded diagnostics.
- Added Harness `[trace]` and runtime Exporter configuration, plus `get_turn()` and `history()` on Harness and ObservingEventStore. No Exporter is enabled by default.
- Completed independent Standards, Spec, and Risk review with real Kimi, Harness, cross-language, and crash-recovery scenarios.

### Fixed

- Model and Tool timing now uses actual execution boundaries; Compaction and inference are distinguished by purpose.
- Recovery seed preserves open Tool/Turn state without replaying closed history or duplicating live Sessions.
- Sync Exporters run off the event loop; close remains bounded when Exporters suppress cancellation, while residual synchronous calls are explicitly reported.
- Trace projection normalizes missing timing fields, validates boolean and enum inputs, avoids duplicate export on idempotent append, and counts queued plus in-flight drops.
- Observability implementation and tests were simplified by sharing timing, enum, query, and setup logic without changing AgentLoop control flow.

## 0.3.0rc2 - 2026-11-09

### Fixed

- Broken stdio pipes now confirm delayed process exits with a bounded wait instead of misreporting EOF as backpressure; true drain timeouts retain backpressure semantics.

### Release note

- The public `v0.3.0rc1` tag was blocked before PyPI/GitHub Release artifacts by this EOF race. It is not moved or reused; rc2 supersedes it for release verification.

## 0.3.0rc1 - 2026-11-09

### Added

- Added strict, versioned Harness TOML configuration and assembly over the existing AgentLoop.
- Added CompositeToolRuntime with Python `module:register` and namespaced stdio worker routing.
- Added persistent JSON-RPC stdio driver with lazy/eager startup, cancellation, timeout termination, crash uncertainty, resource locks, and asset references.
- Added Python, Rust, and C++ reference workers plus an offline debugging CLI.
- Added Harness Skill discovery, dependency validation, on-demand `skill_view`, examples, and extension documentation.

### Fixed

- Direct and repeated Task cancellation, including handshake and termination waits, now notifies and reclaims stdio workers with resource-locking outcomes.
- Stdio writes have bounded backpressure handling; shutdown responses are flushed before native worker exit, and cancelled close still reaps workers.
- Cancellation counts are balanced when Tool outcomes replace Task cancellation; chunked stdio frames support concurrent multi-MiB messages.
- Rust/C++ workers use real JSON parsing, escaped serialization, and concurrent responses.
- Catalog Schema validation, normalized secret rejection, strict typing, and JSON CLI usage errors.
- Stdio names use `namespace__remote_name`; Composite rejects Provider-incompatible names before model calls.
- Lifecycle locking covers lazy start/close races, workers do not inherit Provider credentials, and strict result/frame limits require asset references for large content.
- Shared three-language conformance and clean-wheel CI/release checks; examples are included in sdist.

### Preserved

- Existing AgentLoop, BatchExecutor, ToolRegistry, whole-batch validation, result ordering, recovery, and delivery semantics remain unchanged.

## 0.2.0rc1 - 2026-11-09

### Added

- Directory-based `SkillRegistry` for third-party `SKILL.md` discovery and on-demand loading.
- `skill_view` Tool handler with metadata results and honest not-found errors.
- Frontmatter validation for required fields, duplicate names, required Tools, and minimum Loop versions.
- Eight new directory-Skill tests; the complete offline suite now has 38 tests.

## 0.1.0rc2 - 2026-11-08

### Fixed

- Rejected Tool batches no longer project dangling assistant `tool_calls` into the next Provider request. Rejection facts remain in Trajectory while subsequent requests contain only legal assistant text and protocol correction messages.

### Verified

- Added 12 live Kimi scenarios covering OpenAI and Anthropic text, Tool rounds, real parallel execution, exclusive truncation, unknown/resource recovery, steer, cancellation, Compaction, protocol correction, WorkingContext, `concludes_turn`, and delivery-only recovery.
- All 30 offline tests, `ruff`, and `mypy` remain green.

## 0.1.0rc1 - 2026-11-07

### Added

- DSH-aligned Turn/Step AgentLoop with 4D integer coordinates and writer fencing.
- Append-only Trajectory with `surface_op` watermark projection and WorkingContext folding.
- Closed five-variant Tool outcomes, whole-batch JSON Schema validation, parallel pools, and exclusive barriers.
- In-memory and SQLite EventStore implementations with atomic commits, idempotency, and recovery.
- Bounded model retries, protocol correction, Compaction, cancellation, and delivery-only recovery.
- OpenAI-compatible and Anthropic streaming Provider adapters.
- Contract, concurrency, crash-recovery, and recorded-SSE tests, with CI and wheel/sdist release automation.

### Verification limits

- Real hosted-model smoke is not part of the recorded-provider test suite.
- nika consumer integration is not included in this release candidate.
- Concurrent writers across multiple processes are rejected rather than coordinated.
