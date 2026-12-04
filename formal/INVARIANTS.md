# nextloop Invariants and Executable Verification

This catalog records the implicit and explicit invariants of the nextloop runtime, where each lives in code, and how it is verified:

- **Model checking**: `formal/model_check.py` runs an exhaustive bounded BFS over deterministic Event-log state machines, calling the **production** pure folds in `nextloop.events` (`repair_events`, `pending_approval`, `active_resource_locks`, `pending_final_messages`, `verify_idempotent_append`, `TraceProjector`).
- **Property & differential tests**: `tests/properties/` explores seeded crash/interleaving schedules against both `InMemoryEventStore` and `SQLiteEventStore`, plus optional Hypothesis strategies for data/Unicode/SSE boundaries.
- **Mutation gate**: `formal/test_mutations.py` (via `tests/properties/test_formal_model.py`) injects one historical bug per class and requires a bounded counterexample for every mutation.

## Event log and Store

| ID | Invariant | Production anchor | Verified by |
|---|---|---|---|
| INV-LOG-1 | Committed `seq` is contiguous `1..N`; batch append is atomic; `event_id` is unique per Session. | `adapters/memory.py`, `adapters/sqlite.py` | Model checker + Store contract + differential parity |
| INV-LOG-2 | Idempotent append: identical `(event_id, type, coordinates, surface_op, payload)` returns existing events; changed content or erased payload fails closed with `InvariantViolation`/`PayloadErasedError` on **both** Stores. | `events/codec.py:verify_idempotent_append`, `adapters/sqlite.py:append` | Model checker + CE-4 regression |
| INV-LOG-3 | `turn` is non-decreasing along `seq` for all execution facts (post-crash `DELIVERY_COMMITTED`/`DELIVERY_UNKNOWN` receipts are the explicit exception: they carry the **origin** Turn coordinate at the log tail); `step` increments by 1 per `begin_step`; `attempt ∈ [1, max_provider_attempts]`. | `driver.py:ExecutionFrame`, `loop.py:recover`, `execute/model.py` | Model checker |
| INV-CFG-1 | `LoopConfig` rejects non-positive parallelism/window/attempts, negative budgets, booleans-as-ints, and `full_max_bytes < tool_result_bytes` at construction. | `contracts.py:LoopConfig.__post_init__` | CE-3 regression + boundary properties |

## Turn, Step, and Delivery lifecycle

| ID | Invariant | Production anchor | Verified by |
|---|---|---|---|
| INV-TURN-1 | At most one `TURN_END` per `turn`. | `driver.py:TurnFinalizer`, `events/repair.py` | Model checker + finalizer race tests |
| INV-TURN-2 | Every `STEP_START` has exactly one `STEP_END` before `TURN_END`; no `STEP_END` without `STEP_START`. | `driver.py`, `events/repair.py:_interrupted_step_events` | Model checker |
| INV-TURN-3 | After `TURN_END(turn)`, only post-turn delivery/session facts (`DELIVERY_COMMITTED`, `DELIVERY_UNKNOWN`, deadline `CANCELLATION_REQUESTED`, `RESOURCE_RELEASED`) may carry that `turn`; no new Step, Message, Tool, or Input execution facts. | `driver.py:SessionExecution`, `loop.py:release_resource`, `events/repair.py` | Model checker |
| INV-TURN-4 | Commit-before-Deliver: `FINAL_MESSAGE` + `TURN_END` are durable before `DeliveryOwner.deliver`; recovery redelivers with the same `final_message_id` and never reruns model or Tools. Delivery-only tails after `TURN_END` intentionally do not re-emit a closed `TurnTrace`. | `driver.py:TurnFinalizer`, `events/repair.py:pending_final_messages`, `events/trace.py` | Model checker + fault matrix |

## Tool Intent, dispatch, outcomes, and resource locks

| ID | Invariant | Production anchor | Verified by |
|---|---|---|---|
| INV-TOOL-1 | No orphan results: every `TOOL_RESULT` pairs to exactly one visible, non-rejected Tool Intent `(origin_turn, origin_step, call_id)` or a dispatched `TOOL_CALL` in its Turn. | `events/repair.py`, `events/trace.py` | Model checker |
| INV-TOOL-2 | Whole-batch validation and approval checks precede resource-block and budget admission; any validation issue dispatches zero Tools. | `execute/batch.py:BatchExecutor.execute` | Model checker + batch properties |
| INV-TOOL-3 | Fence-before-dispatch: `TOOL_CALL` commits and `check_writer()` succeeds before `ToolRuntime.execute`; a dispatched Tool is **never** automatically replayed. | `execute/batch.py:_run_one` | Model checker + lease fault matrix |
| INV-TOOL-4 | Exclusive error, `Cancelled`/`Uncertain*`, or `concludes_turn=True` truncates all unstarted siblings to `Skipped`; outcomes preserve model order. | `execute/batch.py` | Differential batch properties |
| INV-TOOL-5 | Explicit reconciliation is restricted to `READ_ONLY`/`IDEMPOTENT` uncertain operations; at most one successful `RECONCILIATION_RESULT` per `operation_id`. | `driver.py:run_reconciliation` | Model checker |
| INV-LOCK-1 | Uncertainty locks are **holder-tracked** per `operation_id`: a shared resource stays locked until its last uncertain holder reconciles successfully, or an operator appends `RESOURCE_RELEASED`. | `events/repair.py:active_resource_locks` | Model checker + CE-2 regression |

## Input, Approval, Compaction, and Projection

| ID | Invariant | Production anchor | Verified by |
|---|---|---|---|
| INV-INPUT-1 | Log is the source of truth: `pending = INPUT_ACCEPTED \ USER_MESSAGE` keyed by `input_id`, ordered by latest acceptance `seq`, independent of Compaction. | `events/codec.py:fold_projection_facts`, `events/pending.py` | Model checker + log-algebra properties |
| INV-INPUT-2 | Reusing a non-empty `input_id` with different content raises `InvariantViolation` before any commit; `SessionExecution.append_locked` never rewinds `seq` on idempotent replay. | `driver.py`, `loop.py` | Model checker + CE-5 regression |
| INV-APPROVAL-1 | Durable grant before dispatch; strict `bool` decisions; policy/schema/expiry/prior-dispatch revalidated inside atomic `attach_writer_checked`. | `driver.py:run_approval_resume` | Model checker + CE-9 regression |
| INV-APPROVAL-2 | No approval deadlock: after `recover()` closes all interrupted Turns, a remaining `pending_approval` is always resumable (zero prior `TOOL_CALL`). Partially dispatched resume batches recover dispatched calls as `UncertainHanging` and undispatched siblings as `Skipped`. | `events/repair.py:_recover_undispatched_approval_calls`, `events/approval.py` | Model checker + CE-1 regression |
| INV-SURFACE-1 | Incremental `execution.surface` equals `store.load_surface()` (`EPOCH` watermark reset + surface facts); rejected steps strip `tool_calls`. | `driver.py:append_locked`, `events/project.py` | Model checker + 10,505-event parity benchmark |
| INV-COMPACT-1 | Compaction records `source_seqs`, preserves latest `WorkingContext`, strictly shrinks replaced bytes, refuses unresolved Tool Intent, and post-compaction capacity checks include in-flight inbox steers. | `events/project.py`, `driver.py:TurnDriver.run` | CE-8 regression + compaction properties |
| INV-TRACE-1 | `TraceProjector.feed` (chunked or seeded) == whole-history `project_traces` == Memory/SQLite parity; Preview never commits. | `events/trace.py` | Model checker + preview properties |

## Leases, Tombstones, and Outbox

| ID | Invariant | Production anchor | Verified by |
|---|---|---|---|
| INV-LEASE-1 | Writer epochs strictly increase on attach; failed checked-attach never advances epoch; stale/expired writers cannot append or dispatch; heartbeat loss returns `FAILED(writer_lease_lost)` without writing facts. | `adapters/sqlite.py`, `adapters/memory.py`, `driver.py` | Model checker + lease state-machine properties |
| INV-DELETE-1 | Session tombstones are irreversible and reentrant: reads, attaches, appends, and outbox resurrection fail closed after `delete_session`. | `adapters/sqlite.py`, `adapters/memory.py`, `adapters/outbox.py` | Deletion state-machine properties |
| INV-OUTBOX-1 | Outbox cursor advances monotonically only across the continuously closed-Turn prefix; attempts are bounded and become auditable gaps; lock ops validate `owner_token`. | `adapters/outbox.py` | Outbox prefix/cursor properties |
