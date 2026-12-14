"""Offline chat streams with a slow tail or a blocked usage write."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2
import pytest

from app.processing.ai import openai_conversation, streaming
from app.processing.ai.openai_conversation import Round, StreamDelta

pytestmark = pytest.mark.anyio


@pytest.fixture(params=["anthropic", "openai"])
def reply(monkeypatch, request):
    tail = asyncio.Event()
    first = asyncio.Event()
    billed = asyncio.Event()
    released = asyncio.Event()

    async def account(**kwargs):
        await released.wait()
        billed.set()

    write = AsyncMock(side_effect=account)
    monkeypatch.setattr(streaming, "record_token_usage", write)
    monkeypatch.setattr(
        streaming, "_daily_token_budget", AsyncMock(return_value=(0, 0))
    )
    monkeypatch.setattr(streaming, "release_connection", AsyncMock())

    tool = SimpleNamespace(type="tool_use", name="query_data", input={}, id="first")
    options = SimpleNamespace(tool=False, unfinished=False)

    async def parts():
        yield "There are "
        first.set()
        await tail.wait()
        yield "42 parks."

    class Anthropic:
        async def __aiter__(self):
            async for part in parts():
                yield SimpleNamespace(
                    type="content_block_delta",
                    delta=SimpleNamespace(type="text_delta", text=part),
                )

            if options.tool:
                yield SimpleNamespace(type="content_block_start", content_block=tool)

        async def get_final_message(self):
            blocks = [SimpleNamespace(type="text", text="There are 42 parks.")]
            if options.tool:
                blocks.append(tool)
            return SimpleNamespace(
                content=blocks,
                usage=SimpleNamespace(input_tokens=20, output_tokens=4),
                stop_reason=None
                if options.unfinished
                else ("tool_use" if options.tool else "end_turn"),
            )

    @asynccontextmanager
    async def stream(**kwargs):
        yield Anthropic()

    async def openai():
        async for part in parts():
            yield StreamDelta(text=part)
        if options.tool:
            yield StreamDelta(tool_name=tool.name)
            yield StreamDelta(usage=(20, 4))
            yield Round(text="There are 42 parks.", finish_reason="tool_calls")
            return
        yield StreamDelta(usage=(20, 4))
        yield Round(
            text="There are 42 parks.",
            finish_reason=None if options.unfinished else "stop",
        )

    monkeypatch.setattr(
        streaming,
        "open_conversation",
        lambda *a, **kw: SimpleNamespace(
            stream=openai, add_tool_results=lambda *_: None
        ),
    )
    adapter = (
        streaming._stream_anthropic_chat
        if request.param == "anthropic"
        else streaming._stream_openai_chat
    )
    events = adapter(
        "hello",
        "system",
        AsyncMock(),
        SimpleNamespace(id=uuid.uuid4()),
        set(),
        [],
        model="offline",
        client=SimpleNamespace(messages=SimpleNamespace(stream=stream)),
        port=SimpleNamespace(),
    )
    return SimpleNamespace(
        first=first,
        tail=tail,
        released=released,
        billed=billed,
        write=write,
        events=events,
        options=options,
    )


@pytest.mark.parametrize("disconnect", [False, True])
async def test_answer_is_coalesced_and_billing_survives_disconnect(reply, disconnect):
    task = asyncio.create_task(anext(reply.events))
    try:
        await asyncio.wait_for(reply.first.wait(), timeout=2)
        assert not task.done(), "a later tool call could still suppress this prefix"
        reply.tail.set()
        assert await asyncio.wait_for(task, timeout=2) == {
            "type": "token",
            "text": "There are 42 parks.",
        }
        assert not reply.billed.is_set()
        if disconnect:
            await reply.events.aclose()
        reply.released.set()
        if not disconnect:
            assert [e["type"] async for e in reply.events] == ["actions", "done"]
        await asyncio.wait_for(reply.billed.wait(), timeout=2)
        reply.write.assert_awaited_once()
        assert reply.write.await_args.kwargs["input_tokens"] == 20
        assert reply.write.await_args.kwargs["output_tokens"] == 4
    finally:
        reply.released.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await reply.events.aclose()


async def test_eof_without_a_stop_reason_hides_the_snapshot_and_bills_once(
    reply, monkeypatch
):
    reply.options.unfinished = True
    reply.tail.set()
    provider = SimpleNamespace(stream_chat_events=lambda **kwargs: reply.events)
    monkeypatch.setattr(streaming, "get_ai_provider", lambda _: provider)
    monkeypatch.setattr(
        streaming, "resolve_provider", AsyncMock(return_value=("offline", "model", {}))
    )
    events = streaming.stream_chat_edit(
        AsyncMock(),
        SimpleNamespace(),
        set(),
        "hello",
        [],
        system_prompt_override="system",
        port=SimpleNamespace(),
    )
    try:
        assert (await asyncio.wait_for(anext(events), timeout=2))["type"] == "error"
        await events.aclose()
        reply.released.set()
        await asyncio.wait_for(reply.billed.wait(), timeout=2)
        reply.write.assert_awaited_once()
        assert reply.write.await_args.kwargs["input_tokens"] == 20
        assert reply.write.await_args.kwargs["output_tokens"] == 4
    finally:
        reply.released.set()
        await events.aclose()
        await reply.events.aclose()


async def test_deadline_stops_a_stalled_provider_without_releasing_partial_text(
    reply, monkeypatch
):
    monkeypatch.setattr(streaming, "MAX_STREAMING_WALL_CLOCK_SECONDS", 0.05)
    async with asyncio.timeout(2):
        events = [event async for event in reply.events]
    assert reply.first.is_set()
    assert [e["type"] for e in events] == ["error"]
    assert "too long" in events[0]["message"]
    reply.write.assert_not_awaited()


async def test_transport_failure_before_completion_propagates(reply, monkeypatch):
    monkeypatch.setattr(reply.tail, "wait", AsyncMock(side_effect=OSError("reset")))
    with pytest.raises(OSError, match="reset"):
        await anext(reply.events)
    reply.write.assert_not_awaited()


async def test_cancellation_during_the_provider_read_propagates(reply):
    task = asyncio.create_task(anext(reply.events))
    await asyncio.wait_for(reply.first.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reply.write.assert_not_awaited()


async def test_late_native_tool_never_exposes_text_at_the_round_limit(
    reply, monkeypatch
):
    async def noop(*args, **kwargs):
        yield {"type": "tool_result", "tool": "query_data"}

    monkeypatch.setattr(streaming, "MAX_TOOL_ROUNDS", 1)
    monkeypatch.setattr(streaming, "_execute_and_yield_tools", noop)
    reply.options.tool = True
    reply.tail.set()
    reply.released.set()
    events = [e async for e in reply.events]
    assert events[0]["type"] == "tool_start"
    assert not any(e["type"] == "token" for e in events)
    assert events[-1] == {"type": "done", "explanation": ""}
    reply.write.assert_awaited_once()


def _provider_events(style, incomplete):
    from tests.test_ai_truncated_replies import _chat_chunks, _responses_events

    usage = SimpleNamespace(input_tokens=5, output_tokens=5)
    if style == "anthropic":
        message = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="42 parks.")],
            usage=usage,
            stop_reason="end_turn",
        )
        events = [SimpleNamespace(type="message_stop", message=message)]
    elif style == "responses":
        events = _responses_events("42 parks.", "completed")
    else:
        events = _chat_chunks("42 parks.", "stop")
        events.append(
            SimpleNamespace(
                choices=[], usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5)
            )
        )

    if incomplete:
        # Completions can report usage before a stalled final choice.
        events = events[-1:] if style == "chat_completions" else []
    return events


def _chat_events(monkeypatch, style, stream, account):
    @asynccontextmanager
    async def anthropic_stream(**kwargs):
        try:
            yield stream
        finally:
            await stream.close()

    monkeypatch.setattr(
        streaming, "_daily_token_budget", AsyncMock(return_value=(0, 0))
    )
    monkeypatch.setattr(streaming, "release_connection", AsyncMock())
    monkeypatch.setattr(streaming, "record_token_usage", account)
    adapter = streaming._stream_anthropic_chat
    if style != "anthropic":
        adapter = streaming._stream_openai_chat
        monkeypatch.setattr(openai_conversation.settings, "openai_api_style", style)
        factory = (
            "create_response" if style == "responses" else "create_chat_completion"
        )
        monkeypatch.setattr(
            openai_conversation, factory, AsyncMock(return_value=stream)
        )

    return adapter(
        "question",
        "system",
        AsyncMock(),
        SimpleNamespace(id=uuid.uuid4()),
        set(),
        [],
        model="offline",
        client=SimpleNamespace(
            messages=SimpleNamespace(stream=anthropic_stream),
            responses=AsyncMock(),
            chat=AsyncMock(),
        ),
        port=SimpleNamespace(),
    )


async def _collect_chat(monkeypatch, style, stream, account):
    return [e async for e in _chat_events(monkeypatch, style, stream, account)]


async def _close_transport(stall, release):
    if stall == "anthropic_reset":
        raise anthropic.APIConnectionError(
            request=httpx2.Request("POST", "https://offline.invalid")
        )
    if stall == "close_os_error":
        raise OSError("connection reset")
    if stall == "close_http_error":
        raise httpx2.CloseError("connection reset")
    if stall != "eof":
        await release.wait()


@pytest.mark.parametrize("style", ["anthropic", "responses", "chat_completions"])
@pytest.mark.parametrize(
    "stall",
    [
        "eof",
        "close",
        "close_os_error",
        "close_http_error",
        "disconnect",
        "read_and_close",
        "cancel_read_and_close",
    ],
)
async def test_stream_bounds_provider_read_and_cleanup(monkeypatch, style, stall):

    reading = asyncio.Event()
    closing = asyncio.Event()
    closed = asyncio.Event()
    release = asyncio.Event()
    providers = set()
    incomplete = stall in ("read_and_close", "cancel_read_and_close")
    billed = asyncio.Event()
    recorded = []
    events = _provider_events(style, incomplete)

    class Stream:
        async def __aiter__(self):
            providers.add(asyncio.current_task())
            for event in events:
                yield event
            reading.set()
            try:
                await release.wait()
            finally:
                # The SDK's raw iterator and the outer stream manager can
                # each wait on closing the same stalled HTTP body.
                if incomplete:
                    await release.wait()

        async def close(self):
            closing.set()
            try:
                await _close_transport(stall, release)
            finally:
                closed.set()

    async def account(**kwargs):
        recorded.append((kwargs["input_tokens"], kwargs["output_tokens"]))
        billed.set()

    monkeypatch.setattr(
        streaming,
        "MAX_STREAMING_WALL_CLOCK_SECONDS",
        30 if stall == "cancel_read_and_close" else 0.1,
    )
    async with asyncio.timeout(2):
        task = asyncio.create_task(_collect_chat(monkeypatch, style, Stream(), account))
        try:
            if incomplete:
                await reading.wait()
                if stall == "cancel_read_and_close":
                    task.cancel()
                # A direct await would propagate the test timeout into the
                # blocked close and could make the provider look bounded.
                done, _ = await asyncio.wait({task}, timeout=0.5)
                assert task in done, "provider cleanup held the SSE caller"
                if stall == "cancel_read_and_close":
                    assert task.cancelled()
                else:
                    assert [e["type"] for e in task.result()] == ["error"]
                await closing.wait()
                assert not closed.is_set(), "timeout waited for a blocked close"
                await closed.wait()
                assert all(t.done() for t in providers)
                if style != "chat_completions":
                    assert not recorded
                    return
            elif stall == "disconnect":
                await closing.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                out = await task
                assert out[0] == {"type": "token", "text": "42 parks."}
                assert out[-1] == {"type": "done", "explanation": "42 parks."}
            assert closing.is_set()
            await billed.wait()
            assert recorded == [(5, 5)]
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, *providers, return_exceptions=True)


@pytest.mark.parametrize(
    ("style", "exit_mode"),
    [
        (style, mode)
        for style in ("anthropic", "chat_completions")
        for mode in ("close_os_error", "close_http_error", "cancel")
    ]
    + [("anthropic", "anthropic_reset")],
)
@pytest.mark.parametrize("finished", [True, False])
async def test_sdk_closes_during_iteration(monkeypatch, style, exit_mode, finished):
    """The SDK may close the body before its iterator returns control at EOF."""
    from tests.test_ai_truncated_replies import _chat_chunks

    closing = asyncio.Event()
    closed = asyncio.Event()
    billed = asyncio.Event()
    written = []

    async def account(**kwargs):
        written.append((kwargs["input_tokens"], kwargs["output_tokens"]))
        billed.set()

    class Stream:
        close = AsyncMock(side_effect=closed.set)

        async def __aiter__(self):
            if style == "anthropic":
                self.current_message_snapshot = SimpleNamespace(
                    content=[SimpleNamespace(type="text", text="42 parks.")],
                    usage=SimpleNamespace(input_tokens=16, output_tokens=0),
                    stop_reason=None,
                )
                yield SimpleNamespace(
                    type="message_start", message=self.current_message_snapshot
                )
                self.current_message_snapshot.usage.output_tokens = 5
                self.current_message_snapshot.stop_reason = (
                    "end_turn" if finished else None
                )
                yield SimpleNamespace(type="message_delta")
            else:
                yield _chat_chunks("42 parks.", None)[0]
                if finished:
                    yield _chat_chunks("", "stop")[0]
            closing.set()
            await _close_transport(exit_mode, asyncio.Event())

    if exit_mode == "cancel" and style == "chat_completions" and finished:
        # No usage ever arrives. The original deadline must still close the stream.
        monkeypatch.setattr(streaming, "MAX_STREAMING_WALL_CLOCK_SECONDS", 0.1)
    async with asyncio.timeout(2):
        task = asyncio.create_task(_collect_chat(monkeypatch, style, Stream(), account))
        if exit_mode == "cancel":
            await closing.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await closed.wait()
        elif not finished:
            with pytest.raises(
                (OSError, httpx2.TransportError, anthropic.APIConnectionError)
            ):
                await task
        else:
            out = await task
            assert out[-1] == {"type": "done", "explanation": "42 parks."}

        if style == "anthropic":
            await billed.wait()
            assert written == [(16, 5)]
        else:
            assert not written


@pytest.mark.parametrize(
    "failure", [httpx2.CloseError, httpx2.ReadError, httpx2.ReadTimeout]
)
@pytest.mark.parametrize("finished", [True, False])
async def test_openai_sdk_transport_failure(monkeypatch, failure, finished):
    from openai import APIConnectionError

    from tests.test_openai_responses_api import _sdk_client

    class Body(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            if finished:
                yield b'data: {"choices":[{"index":0,"delta":{"content":"42 parks."}}]}\n\n'
                yield b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            else:
                yield (
                    b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
                    b'"id":"first","type":"function","function":{"name":"query_data",'
                    b'"arguments":"{}"}}]}}],"usage":{"prompt_tokens":16,"completion_tokens":5}}\n\n'
                )
            if failure is not httpx2.CloseError:
                raise failure("read failed")

        async def aclose(self):
            if failure is httpx2.CloseError and not self.closed:
                self.closed = True
                raise failure("close failed")

    def respond(request):
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Body()
        )

    billed = asyncio.Event()
    account = AsyncMock(side_effect=lambda **kwargs: billed.set())
    execute = AsyncMock()
    monkeypatch.setattr(streaming, "_execute_chat_tool", execute)
    async with _sdk_client(respond) as client:
        stream = await client.chat.completions.create(
            model="offline",
            messages=[{"role": "user", "content": "question"}],
            stream=True,
        )
        chat = _collect_chat(monkeypatch, "chat_completions", stream, account)
        if finished:
            out = await chat
            assert out[0] == {"type": "token", "text": "42 parks."}
            assert out[-1] == {"type": "done", "explanation": "42 parks."}
            account.assert_not_awaited()
        else:
            with pytest.raises(APIConnectionError):
                await chat
            await asyncio.wait_for(billed.wait(), timeout=2)
            account.assert_awaited_once()
            assert account.await_args.kwargs["input_tokens"] == 16
            assert account.await_args.kwargs["output_tokens"] == 5
        execute.assert_not_awaited()


@pytest.mark.parametrize("tool", [False, True])
async def test_slow_usage_write_can_finish_after_the_chat_deadline(
    reply, monkeypatch, tool
):
    reply.options.tool = tool
    now = 0
    monkeypatch.setattr(streaming, "time", SimpleNamespace(monotonic=lambda: now))
    first = asyncio.create_task(anext(reply.events))
    try:
        async with asyncio.timeout(2):
            await reply.first.wait()
            now = streaming.MAX_STREAMING_WALL_CLOCK_SECONDS
            reply.tail.set()
            if tool:
                assert (await first)["type"] == "tool_start"
            else:
                assert (await first)["type"] == "token"
                assert [e["type"] async for e in reply.events] == ["actions", "done"]
            assert not reply.billed.is_set()
            reply.released.set()
            await reply.billed.wait()
            reply.write.assert_awaited_once()
    finally:
        reply.released.set()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await reply.events.aclose()


@pytest.mark.parametrize("split_usage", [False, True])
@pytest.mark.parametrize("disconnect", [None, "close", "before_usage", "cancel"])
async def test_chat_completion_visible_before_usage_and_close(
    monkeypatch, disconnect, split_usage
):
    release_usage = asyncio.Event()
    release_close = asyncio.Event()
    closing = asyncio.Event()
    billed = asyncio.Event()
    account = AsyncMock(side_effect=lambda **kwargs: billed.set())

    class Stream:
        async def __aiter__(self):
            answer, usage = _provider_events("chat_completions", False)
            if split_usage:
                yield SimpleNamespace(
                    choices=[],
                    usage=SimpleNamespace(prompt_tokens=5, completion_tokens=0),
                )
                usage.usage.prompt_tokens = 0
            yield answer
            await release_usage.wait()
            yield usage

        async def close(self):
            closing.set()
            await release_close.wait()

    events = _chat_events(monkeypatch, "chat_completions", Stream(), account)
    try:
        async with asyncio.timeout(2):
            assert await anext(events) == {"type": "token", "text": "42 parks."}
            account.assert_not_awaited()
            if disconnect == "before_usage":
                await events.aclose()
            elif disconnect == "cancel":
                pending = asyncio.create_task(anext(events))
                asyncio.get_running_loop().call_soon(pending.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await pending
            release_usage.set()
            await closing.wait()
            if disconnect == "close":
                await events.aclose()
            elif disconnect is None:
                release_close.set()
                assert [e["type"] async for e in events] == ["actions", "done"]
            await billed.wait()
            account.assert_awaited_once()
            assert account.await_args.kwargs["input_tokens"] == 5
            assert account.await_args.kwargs["output_tokens"] == 5
    finally:
        release_usage.set()
        release_close.set()
        await events.aclose()
