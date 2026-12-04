# Architecture and import contract

Status: accepted for 0.5.0.

## Execution path

```mermaid
flowchart LR
    Input[TurnContext / steer / cancel] --> Loop[AgentLoop]
    Loop -->|CandidateRequest| Provider[ModelProvider]
    Provider -->|ModelResponse| Loop
    Loop -->|conditional append| Store[(EventStore)]
    Loop -->|TOOL_CALL committed; check_writer| Tools[ToolRuntime]
    Tools -->|ToolOutcome| Loop
    Store -->|surface events| Projection[Conversation Projection]
    Projection -->|next CandidateRequest| Loop
    Loop -->|FINAL_MESSAGE + TURN_END committed| Delivery[DeliveryOwner]
    Store -->|full ordered history| Recovery[Crash Recovery]
    Recovery -->|crash closers only| Store
    Recovery -->|same final_message_id| Delivery
    Store -->|committed events| Traces[Trace Projection]
```

`AgentLoop` coordinates the work. `EventStore` orders Events and checks which writer may append them. Providers, Tools, Delivery, and storage connect through adapters. Pure functions in `events/` build Conversation and Trace views from the Event log. Preview output is temporary and never enters that log.

## Rules the runtime must preserve

- Every append checks `writer_epoch` and `expected_seq` together. If an owner lease is configured, the same transaction also checks the owner and expiry. Stores without an owner keep the legacy behavior.
- A `TOOL_CALL` is committed before a Tool runs. `check_writer()` runs again immediately before `ToolRuntime.execute()`.
- Recovery never replays a dispatched Tool. A missing result becomes an explicit skipped or uncertain outcome.
- `FINAL_MESSAGE` and `TURN_END` are committed before Delivery. Delivery may happen more than once, so owners deduplicate by `final_message_id`.
- Pending Input comes from `INPUT_ACCEPTED` and `USER_MESSAGE` Events with the same `input_id`. A later Step boundary records its consumption. The in-memory inbox only wakes the Loop.
- Traces are derived from committed Events. An export failure cannot change a Turn result.

### Ownership, export, and deletion

Owner leases are optional. The same owner can take over after a restart. A different owner must wait for expiry or use an explicit force. Heartbeats renew leases independently of Event appends, and the Store clock decides expiry. SQLite supports same-host process contention, not distributed coordination.

`SQLiteOutbox` lets callers export Traces durably. Whole-Session deletion uses tombstones to block further access, removes local Trace/Outbox state, and purges SQLite bytes. It does not delete third-party exports or external assets.

## Performance boundaries

- **Incremental `ProjectionState`**: each Turn seeds once from `load_surface()` and folds newly committed Events in O(1) per Event (handling Pending-Input injection anchors, approval-result anchors, retroactive rejected-batch stripping, and Compaction epoch resets). Canonical request bytes are assembled from pre-encoded per-Message segments and match whole-history `project_events` byte for byte.
- **Coalesced durability barriers**: a normal Tool Step performs **3** SQLite write transactions instead of 6 — pre-model (`STEP_START` + consumed `USER_MESSAGE`s), pre-dispatch (`ASSISTANT_ATTEMPT`s + `ASSISTANT_MESSAGE` + first `TOOL_CALL`, fenced before execution), and post-Tool (`TOOL_RESULT` + `STEP_END`). `FINAL_MESSAGE`/`TURN_END` and `INPUT_ACCEPTED` keep their strict durability barriers.
- **O(1) `SessionSummary` + single-round-trip startup**: both built-in Stores incrementally maintain accepted/pending Inputs, pending Approval, holder-tracked resource locks, and completed Input outcomes inside the append transaction. `attach_session_writer` checks dedup/Approval/conflicts, advances the writer epoch, and commits initial Turn Events in one database round trip without scanning full history (open Turns and cross-Turn `resume`/`retry_operation` still load full history).
- **Zero-copy immutable Memory payloads & bounded history queries**: Memory Events freeze payloads on write so reads skip `deepcopy` while rejecting mutation. `query_history` uses `load_turn_range` (backed by SQLite's `session_events_turn_idx`) whenever no cross-Turn origin references require a full scan.
- **Linear streaming & zero-copy UTF-8 paging**: Providers and `PreviewChannel` accumulate delta fragments in lists (O(L) `join` instead of O(L²) string concatenation); UTF-8 paging slices raw byte buffers by codepoint boundaries without decode/re-encode round trips.
- **Rolling parallel scheduling**: `BatchExecutor` schedules parallel groups through a semaphore-bounded rolling pool instead of chunked `gather`, preserving model-order outcomes and barrier truncation.

Run the parity and latency benchmarks:

```bash
.venv/bin/python tests/projection_benchmark.py
.venv/bin/python tests/turn_projection_benchmark.py
.venv/bin/python tests/long_session_benchmark.py
.venv/bin/python formal/model_check.py
```

`projection_benchmark.py` checks 10,505-Event Memory/SQLite/incremental parity; `turn_projection_benchmark.py` measures 100/400-Step Turns on both Stores; `long_session_benchmark.py` measures single-Turn startup and latest-Turn Trace queries on a 6,300-Event Session; `formal/model_check.py` exhaustively checks the bounded Event state machine and kills historical-bug mutations. `tests/test_performance_gates.py` enforces latency and transaction-count gates in pytest. Timings describe the test environment, not a latency guarantee for other machines.

## Import contract

The root `nextloop` package keeps its original 101 frozen convenience re-exports as a strict subset, plus explicitly registered additive DX exports (`tool`, `EventStoreWrapper`, `ToolRuntimeWrapper`, `FilteredToolRuntime`, `provider_from_callable`, `make_working_context_message`, `make_clear_working_context_message`). `tests/test_import_contract.py` rejects accidental removals, unregistered additions, or duplicates.

Stable integration paths:

- `nextloop.contracts`: public data types, errors, enums, and adapter Protocols.
- `nextloop.loop`: `AgentLoop`.
- `nextloop.events`: pure Conversation, response, outcome, recovery, and Trace functions.
- `nextloop.adapters`: Memory, SQLite, OpenAI-compatible, Anthropic, and observing Stores.
- `nextloop.execute`: built-in Tool execution and runtime implementations.
- `nextloop.harness`: TOML setup and dependency ownership.
- `nextloop.skills`: directory-backed Skill discovery and loading.
- `nextloop.testing`: Store conformance, broken Stores, and fault injection.

There is no physical `nextloop.core` or `nextloop.extras` package. A future package split must preserve these paths and the root re-exports through compatibility shims. Internal modules such as `driver.py`, `_sse.py`, and stdio transport internals may change without becoming stable integration paths.
