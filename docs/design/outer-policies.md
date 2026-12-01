# Plan mode and goal loops in outer layers

Plan mode (read-only exploration until a human approves a plan) and goal loops (continuing across Turns until an objective is met) are product policies. [ADR-0001](../adr/0001-embeddable-agent-loop.md) keeps them outside `AgentLoop`: the library guarantees single-Turn ordering, validation, recovery, and approval, while your application decides what "read-only" and "done" mean.

You can build both on the existing public interfaces without changing the core. Two offline examples show how:

```bash
python examples/plan_mode.py
python examples/goal_loop.py
```

## Plan mode with a ToolRuntime decorator

Wrap your `ToolRuntime` in a policy decorator and pass it to `TurnContext.tools`:

```text
Model proposes Tool Calls
  → PlanModeRuntime.catalog()   (limits which Tools the model sees each Step)
  → PlanModeRuntime.validate()  (blocks disallowed Calls before TOOL_CALL)
  → ApprovalPolicy on exit_plan_mode
  → Turn ends as approval_pending
  → AgentLoop.resume(decisions=...) executes exit_plan_mode in a new Turn
  → next Step sees write Tools in catalog()
```

The example in `examples/plan_mode.py` uses three pieces:

1. **Dynamic `catalog()`.** `AgentLoop` calls `tools.catalog()` before every Step. In `"plan"` mode, `PlanModeRuntime` exposes only `read_file`, `write_plan`, and `exit_plan_mode`. Once `exit_plan_mode` runs after approval, the next Step sees `write_file` too.
2. **Pre-dispatch `validate()`.** Hiding a Tool from `catalog()` is not a security boundary: a model can still emit a call for `write_file` by name. `PlanModeRuntime.validate()` checks every validated call and returns a `ValidationIssue` for disallowed Tools. `AgentLoop` records `TOOL_BATCH_REJECTED` and never commits a `TOOL_CALL`, so no Tool runs.
3. **Durable approval gate.** `exit_plan_mode` declares `ApprovalPolicy(version="plan-gate-v1")`. Calling it suspends the Turn as `approval_pending` before any handler runs. If the human approves, `AgentLoop.resume(decisions=...)` runs the handler, which flips the gate to `"execute"`. If the human rejects (`reject_all=True`), the handler never runs and the Session stays read-only.

Two practical rules:

- **Do not rely on `ToolEffect.READ_ONLY` alone.** `ToolSpec.effect` defaults to `NON_IDEMPOTENT`, and third-party Tools may omit or misstate it. Plan mode also usually needs a controlled write path (such as `write_plan` or a path-scoped `PLAN.md` rule). Define that allowlist in your own policy.
- **Keep dynamic policies outside `CompositeToolRuntime`.** `CompositeToolRuntime` snapshots its Tool catalog at construction and validates calls against that snapshot. `Harness` also wraps supplied Tools in `CompositeToolRuntime` (for Skills and `read_tool_result`). A dynamic decorator placed *underneath* `Harness` will be frozen at its initial mode. Attach mode-aware decorators at the outermost `TurnContext.tools` seam, as the example does with `AgentLoop` directly.

## Goal loops with an outer runner

`AgentLoop.run(TurnContext)` executes one Turn and returns a `TurnOutcome`. A goal loop is an outer driver that starts another Turn only while the goal is still active:

```text
GoalRunner
  → Turn 1: loop.run(objective) → succeeded, goal still active
  → check goal state, TurnOutcome.status, and cumulative budget
  → Turn 2: loop.run(continuation prompt on the same session_id + EventStore)
  → model calls report_goal(status="completed", ...)
  → Completed(..., concludes_turn=True) ends the Turn; GoalRunner stops
```

`examples/goal_loop.py` shows the pattern:

- **Explicit completion.** The model calls `report_goal(status, summary)` when it has evidence of completion or is blocked. The handler updates the outer `GoalState` and returns `Completed(summary, concludes_turn=True)`. You can replace or supplement this with deterministic checks (for example, a passing test suite) owned by your application.
- **Cross-Turn budgets.** Limits in `LoopConfig` (`max_steps`, `max_total_tokens`, `turn_deadline_seconds`) apply to a single Turn. `GoalRunner` enforces outer budgets by counting Turns and summing `TurnTrace.usage` from `project_traces()` across the Session's committed Events.
- **Honest stopping.** If a Turn ends as anything other than `succeeded` (`failed`, `blocked`, `cancelled`, or `approval_pending`), `GoalRunner` stops instead of blindly starting another Turn. If the Turn or token budget runs out while the goal is still active, it returns `budget_exhausted`.

## Verify the examples

Run the examples and their contract tests:

```bash
.venv/bin/python examples/plan_mode.py
.venv/bin/python examples/goal_loop.py
.venv/bin/pytest -q tests/test_plan_mode_example.py tests/test_goal_loop_example.py
```

The tests verify that:

- A sneaky `write_file` call in plan mode is rejected before `TOOL_CALL` and leaves the workspace unchanged.
- Approving `exit_plan_mode` enables `write_file` on the next Step; rejecting it keeps the Session read-only.
- `GoalRunner` continues onto a second Turn on the same Session until `report_goal` completes the goal.
- Turn and cumulative token budgets stop the runner with `budget_exhausted` rather than claiming success.
