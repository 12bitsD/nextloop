from __future__ import annotations

import runpy

_example = runpy.run_path("examples/plan_mode.py")
# bits:allow(BCS011): read-only example API aliases
PLAN_TEXT = _example["PLAN_TEXT"]
# bits:allow(BCS011): read-only example API aliases
run_demo = _example["run_demo"]


async def test_plan_mode_blocks_writes_until_exit_plan_mode_is_approved():
    result = await run_demo(approve=True)

    assert result["turn1_status"] == "approval_pending"
    assert result["notes_after_turn1"] is None
    assert result["rejected_batches"] == 1
    assert result["turn1_dispatched_tools"] == ["write_plan"]
    assert result["turn2_dispatched_tools"] == ["exit_plan_mode", "write_file"]
    assert "write_file" not in result["turn1_step1_tools"]
    assert "write_file" in result["turn2_step2_tools"]

    assert result["turn2_status"] == "succeeded"
    assert result["mode"] == "execute"
    assert result["workspace"] == {
        "PLAN.md": PLAN_TEXT,
        "notes.txt": "hello from approved plan",
    }
    assert result["final_message"] == "Wrote notes.txt after plan approval."


async def test_plan_mode_rejection_keeps_session_read_only():
    result = await run_demo(approve=False)

    assert result["turn1_status"] == "approval_pending"
    assert result["turn2_status"] == "succeeded"
    assert result["mode"] == "plan"
    assert "notes.txt" not in result["workspace"]
    assert result["rejected_batches"] == 2
    assert result["turn2_dispatched_tools"] == []
    assert "write_file" not in result["turn2_step2_tools"]
    assert result["final_message"] == (
        "Still in plan mode; notes.txt was not written."
    )
