import asyncio

from nextloop import (
    FinishReason,
    Harness,
    InMemoryEventStore,
    ModelResponse,
    ToolCall,
    provider_from_callable,
    tool,
)


@tool(mode="parallel")
def read(path: str) -> str:
    """Read a file"""
    return "hello from nextloop"


async def model(request):
    if request.step == 1:
        return ModelResponse(
            tool_calls=(ToolCall.create("read", "read-1", path="README.md"),),
            finish_reason=FinishReason.TOOL_CALLS,
        )
    assert request.messages[-1].role == "tool"
    return request.messages[-1].content


class StdoutDelivery:
    async def deliver(self, message):
        print(message.content)


async def main():
    async with Harness.create(
        provider=provider_from_callable(model),
        store=InMemoryEventStore(),
        tools=[read],
        system_prompt="Complete the requested Tool round trip.",
        delivery=StdoutDelivery(),
        session_id="example",
    ) as harness:
        outcome = await harness.run("Read README.md")
        assert outcome.status == "succeeded"
        assert outcome.step == 2


if __name__ == "__main__":
    asyncio.run(main())
