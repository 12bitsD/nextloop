from __future__ import annotations

import json
import random

import httpx
import pytest

from nextloop import ToolResultMode
from nextloop.adapters._parameters import check_reserved_parameters
from nextloop.adapters._sse import data_events, read_error_text
from nextloop.adapters.anthropic import AnthropicProvider
from nextloop.adapters.openai import OpenAIProvider
from nextloop.contracts import CandidateRequest, ProviderError
from nextloop.events.outcome import (
    _utf8_prefix,
    _utf8_suffix,
    project_result_content,
    result_page,
)

ALPHABET = ["a", "Z", "é", "中", "🙂", "\n", "\x00", "𝄞"]


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, parts: list[bytes]) -> None:
        self._parts = parts

    async def __aiter__(self):
        for part in self._parts:
            yield part


def _random_unicode(rng: random.Random, max_len: int = 60) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, max_len)))


@pytest.mark.parametrize("seed", range(60))
def test_utf8_paging_roundtrip_progress_and_bounds(seed: int) -> None:
    rng = random.Random(seed)
    text = _random_unicode(rng)
    raw = text.encode("utf-8")
    limit = rng.randint(1, 40)
    chunks = []
    offset = 0
    steps = 0
    while offset < len(raw):
        steps += 1
        assert steps <= len(raw) + 1, "paging stalled"
        page = result_page(text, offset, limit)
        encoded = page.content.encode("utf-8")
        assert len(encoded) <= max(limit, 4)
        if page.next_offset is None:
            assert offset + len(encoded) == len(raw)
            chunks.append(page.content)
            break
        assert page.next_offset > offset
        offset = page.next_offset
        chunks.append(page.content)
    assert "".join(chunks) == text


@pytest.mark.parametrize("seed", range(60))
def test_utf8_prefix_suffix_are_valid_and_bounded(seed: int) -> None:
    rng = random.Random(seed)
    raw = _random_unicode(rng).encode("utf-8")
    limit = rng.randint(0, 50)
    head = _utf8_prefix(raw, limit)
    tail = _utf8_suffix(raw, limit)
    head.decode("utf-8")
    tail.decode("utf-8")
    assert raw.startswith(head)
    assert raw.endswith(tail)
    assert len(head) <= max(limit, 4)
    assert len(tail) <= max(limit, 4)


@pytest.mark.parametrize("mode", [ToolResultMode.PAGED, ToolResultMode.PREVIEW])
@pytest.mark.parametrize("seed", range(25))
def test_projected_result_respects_byte_budget(mode, seed: int) -> None:
    rng = random.Random(seed + 500)
    text = _random_unicode(rng, 400) or "x" * 900
    budget = 256 + rng.randint(0, 128)
    projected = project_result_content(text, mode, "evt_1", budget)
    assert len(projected.encode("utf-8")) <= budget + 8


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(25))
async def test_sse_arbitrary_byte_splits_match_unsplit_stream(
    seed: int,
) -> None:
    rng = random.Random(seed)
    events = [
        ("message", json.dumps({"delta": rng.choice(ALPHABET)}))
        for _ in range(rng.randint(1, 12))
    ]
    wire = "".join(
        f"event: {name}\ndata: {data}\n\n" for name, data in events
    ).encode("utf-8")
    cuts = sorted(rng.sample(range(1, len(wire)), min(8, len(wire) - 1)))
    parts = [
        wire[a:b] for a, b in zip([0, *cuts], [*cuts, len(wire)], strict=True)
    ]
    response = httpx.Response(200, stream=_Chunks(parts))
    assert [item async for item in data_events(response)] == events


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_cls", [OpenAIProvider, AnthropicProvider])
async def test_provider_eof_without_terminal_marker_raises(
    provider_cls,
) -> None:
    if provider_cls is OpenAIProvider:
        payload = 'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
    else:
        payload = (
            "event: content_block_delta\n"
            'data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"hi"}}\n\n'
        )

    import asyncio

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, stream=_Chunks([payload.encode()])
            )
        )
    )
    provider = provider_cls(
        model_id="m",
        base_url="https://api.example.test/v1",
        api_key="key",
        http_client=client,
    )
    request = CandidateRequest("s", 1, 1, (), ())
    with pytest.raises(ProviderError):
        await provider.complete(request, attempt=1, cancel=asyncio.Event())
    await client.aclose()


@pytest.mark.asyncio
async def test_http_error_body_is_capped() -> None:
    text = await read_error_text(
        httpx.Response(500, stream=_Chunks([b"x" * (128 * 1024)]))
    )
    assert len(text.encode()) <= 64 * 1024 + 20
    assert text.endswith("[truncated]")


@pytest.mark.parametrize("seed", range(20))
def test_reserved_wire_parameters_always_rejected(seed: int) -> None:
    rng = random.Random(seed)
    reserved = rng.choice(["model", "messages", "stream", "tools", "system"])
    with pytest.raises(ValueError):
        check_reserved_parameters({reserved: rng.randint(0, 5)})


try:
    from hypothesis import given, settings
    from hypothesis import strategies as st
except ImportError:
    given = None


@pytest.mark.skipif(given is None, reason="hypothesis not installed")
def test_hypothesis_unicode_paging_never_stalls_or_corrupts() -> None:
    assert given is not None

    @settings(max_examples=200, deadline=None)
    @given(
        text=st.text(
            alphabet=st.characters(blacklist_categories=("Cs",)), max_size=300
        ),
        limit=st.integers(min_value=1, max_value=64),
    )
    def check(text: str, limit: int) -> None:
        raw = text.encode("utf-8")
        offset = 0
        out = []
        while offset < len(raw):
            page = result_page(text, offset, limit)
            out.append(page.content)
            if page.next_offset is None:
                break
            assert page.next_offset > offset
            offset = page.next_offset
        assert "".join(out) == text

    check()
