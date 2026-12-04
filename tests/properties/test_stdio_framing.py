from __future__ import annotations

import asyncio
import json
import random
import sys

import pytest

from nextloop import StdioDriver, ToolConfig
from nextloop.execute.stdio_transport import read_frame


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(35))
async def test_frame_reader_reassembles_arbitrary_fragmentation(
    seed: int,
) -> None:
    rng = random.Random(seed)
    frames = [
        json.dumps({"id": i, "payload": "x" * rng.randint(0, 200)}).encode()
        for i in range(rng.randint(1, 10))
    ]
    trailing_newline = rng.choice([True, False])
    wire = b"\n".join(frames) + (b"\n" if trailing_newline else b"")
    reader = asyncio.StreamReader()
    cursor = 0
    while cursor < len(wire):
        size = rng.randint(1, 64)
        reader.feed_data(wire[cursor : cursor + size])
        cursor += size
    reader.feed_eof()
    buffer = bytearray()
    decoded = []
    while True:
        frame = await asyncio.wait_for(read_frame(reader, buffer), timeout=0.5)
        if not frame:
            break
        decoded.append(frame)
    assert decoded == frames
    assert not buffer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "cancel"])
async def test_stdio_timeout_and_cancel_reap_subprocess_without_leaks(
    tmp_path, mode: str
) -> None:
    worker = tmp_path / "hang_worker.py"
    worker.write_text(
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],"
        "'result':{'protocolVersion':'nextloop.stdio/v1'}}), flush=True)\n"
        "    elif req.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],"
        "'result':{'tools':[{'name':'hang','description':'h',"
        "'inputSchema':{'type':'object'}}]}}), flush=True)\n"
        "    else:\n"
        "        time.sleep(5)\n",
        encoding="utf-8",
    )
    driver = StdioDriver(
        ToolConfig(
            driver="stdio",
            command=(sys.executable, str(worker)),
            timeout_seconds=0.05 if mode == "timeout" else None,
            cancel_grace_seconds=0.02,
        )
    )
    await driver.start()
    cancel = asyncio.Event()
    from nextloop import Cancelled, ToolCall, UncertainHanging

    if mode == "cancel":
        task = asyncio.create_task(
            driver.execute(
                ToolCall("c1", "hang", "{}"),
                {},
                session_id="s",
                turn=1,
                step=1,
                cancel=cancel,
            )
        )
        await asyncio.sleep(0.03)
        cancel.set()
        outcome = await asyncio.wait_for(task, timeout=1)
    else:
        outcome = await asyncio.wait_for(
            driver.execute(
                ToolCall("c1", "hang", "{}"),
                {},
                session_id="s",
                turn=1,
                step=1,
                cancel=cancel,
            ),
            timeout=1,
        )
    assert isinstance(outcome, (Cancelled, UncertainHanging))
    if isinstance(outcome, Cancelled):
        assert not outcome.settled
    assert outcome.resource_locks == ("hang",)
    await asyncio.wait_for(driver.close(), timeout=1)
    assert driver._process is None
    assert driver._reader is None
    assert not driver._pending
