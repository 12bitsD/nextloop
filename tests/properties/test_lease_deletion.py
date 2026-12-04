from __future__ import annotations

import random

import pytest

from nextloop import (
    EventStore,
    EventType,
    InMemoryEventStore,
    InvariantViolation,
    NewEvent,
    SessionDeletedError,
    SQLiteEventStore,
    WriterLeaseError,
)


def _stores(tmp_path, clock):
    return [
        InMemoryEventStore(owner_id="A", lease_seconds=5.0, clock=clock),
        SQLiteEventStore(
            str(tmp_path / "lease.db"),
            owner_id="A",
            lease_seconds=5.0,
            clock=clock,
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(20))
async def test_lease_epoch_monotonicity_and_failed_check_atomicity(
    seed: int, tmp_path
) -> None:
    rng = random.Random(seed)
    now = [1000.0]
    for _index, store in enumerate(
        _stores(tmp_path / str(seed), lambda: now[0])
    ):
        epochs = []
        deleted = False
        seq = 0
        for _ in range(25):
            op = rng.randrange(6)
            if op == 0:
                now[0] += rng.choice([0.0, 1.0, 6.0])
            elif op == 1 and not deleted:
                epoch, tail, _ = await store.attach_writer(
                    "s", force=rng.choice([True, False])
                )
                assert not epochs or epoch > epochs[-1]
                assert tail == seq
                epochs.append(epoch)
            elif op == 2 and not deleted:

                def bad_check(events):
                    raise InvariantViolation("reject attach")

                with pytest.raises(InvariantViolation):
                    await store.attach_writer_checked("s", bad_check)
                epoch, tail, _ = await store.attach_writer("s", force=True)
                assert tail == seq
                epochs.append(epoch)
            elif op == 3 and epochs and not deleted:
                current = epochs[-1]
                if rng.choice([True, False]):
                    await store.renew_writer("s", current)
                    await store.check_writer("s", current)
                else:
                    with pytest.raises((InvariantViolation, WriterLeaseError)):
                        await store.check_writer("s", current - 1)
            elif op == 4 and epochs and not deleted:
                drafts = [
                    NewEvent(
                        EventType.TURN_START,
                        turn=seq + 1,
                        step=0,
                        event_id=f"e{seq + 1}",
                    )
                ]
                try:
                    committed = await store.append(
                        "s", epochs[-1], seq + 1, drafts
                    )
                    seq = committed[-1].seq
                except (InvariantViolation, WriterLeaseError):
                    assert len(await store.load_recovery("s")) == seq
            elif op == 5:
                await store.delete_session("s")
                await store.delete_session("s")
                deleted = True
                with pytest.raises(SessionDeletedError):
                    await store.load_recovery("s")
                with pytest.raises((SessionDeletedError, WriterLeaseError)):
                    await store.attach_writer("s", force=True)
        if isinstance(store, SQLiteEventStore):
            store.close()


@pytest.mark.asyncio
async def test_tombstone_blocks_recreation_across_reopen(tmp_path) -> None:
    path = str(tmp_path / "reopen.db")
    store = SQLiteEventStore(path)
    await store.attach_writer("s")
    await store.append(
        "s", 1, 1, [NewEvent(EventType.TURN_START, turn=1, step=0)]
    )
    await store.delete_session("s")
    store.close()

    reopened: EventStore = SQLiteEventStore(path)
    with pytest.raises(SessionDeletedError):
        await reopened.load_recovery("s")
    with pytest.raises(SessionDeletedError):
        await reopened.append(
            "s", 2, 2, [NewEvent(EventType.TURN_END, turn=1, step=0)]
        )
    await reopened.delete_session("s")
    assert "s" not in await reopened.session_ids()
    reopened.close()
