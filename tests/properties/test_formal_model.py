from __future__ import annotations

import pytest
from model_check import MUTATIONS, explore


def test_bounded_event_state_space_is_exhaustively_invariant_safe():
    result = explore(max_states=80_000)
    assert result.violation is None, str(result.violation)
    assert result.exhausted
    assert result.explored_states >= 40_000


@pytest.mark.parametrize("mutation", sorted(MUTATIONS))
def test_historical_bug_mutation_yields_bounded_counterexample(mutation: str):
    result = explore(frozenset({mutation}), max_states=80_000)
    assert result.violation is not None, f"mutation survived: {mutation}"
    assert len(result.violation.trace) <= 8
