from __future__ import annotations

import runpy

_example = runpy.run_path("examples/goal_loop.py")
# bits:allow(BCS011): read-only example API aliases
run_demo = _example["run_demo"]


async def test_goal_runner_continues_across_turns_until_report_goal():
    result = await run_demo(max_turns=3)

    assert result["status"] == "completed"
    assert result["turns_run"] == 2
    assert result["summary"] == "Draft saved and verified."
    assert result["total_input_tokens"] == 30
    assert result["total_output_tokens"] == 13
    assert result["total_tokens"] == 43
    assert result["final_message"] == "Draft saved and verified."


async def test_goal_runner_stops_honestly_when_turn_budget_is_exhausted():
    result = await run_demo(max_turns=1)

    assert result["status"] == "budget_exhausted"
    assert result["turns_run"] == 1
    assert result["summary"] == ""
    assert result["total_tokens"] == 15


async def test_goal_runner_stops_on_cumulative_token_budget():
    result = await run_demo(max_turns=3, max_total_tokens=12)

    assert result["status"] == "budget_exhausted"
    assert result["turns_run"] == 1
    assert result["total_tokens"] == 15
