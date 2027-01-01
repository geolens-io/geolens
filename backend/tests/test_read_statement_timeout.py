"""Transactions on a read request's snapshot session run under the read
statement limit; writes, dataset export and a streamed page as a whole don't."""

from __future__ import annotations

import importlib
import json
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

import app.core.db as db_module
from app.core.config import settings
from app.core.db.read_snapshot import (
    admit_next_snapshot,
    release_for_wait,
    request_session,
)
from app.core.statement_timeout import (
    bound_every_read,
    current_deadline_ms,
    install_api_statement_timeout,
)
from tests.factories import create_dataset, create_user, get_user_id
from tests.test_ogc_features import _cleanup_table, _create_test_table_and_dataset
from tests.test_read_request_snapshot import _request

pytestmark = pytest.mark.anyio

_SLEEP = text("SELECT pg_sleep(1.5)")
_DEADLINE = text(
    "SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'"
)
_READ_DETAIL = (
    "The query took too long. Ask for less data, or ask an administrator to raise "
    "the limit."
)


def _set_limits(monkeypatch, **seconds: int) -> None:
    for name, value in seconds.items():
        monkeypatch.setattr(settings, f"db_{name}_timeout_seconds", value)


@pytest.fixture
def one_second_reads(client, monkeypatch):
    """A 1 s read limit, with the API's listener on the test engine."""
    _set_limits(monkeypatch, read=1)
    install_api_statement_timeout(db_module.engine)


def _sleep_first(monkeypatch, module_name: str, function: str) -> None:
    """Make *function* sleep on the session it is given before it answers."""
    module = importlib.import_module(module_name)
    original = getattr(module, function)

    async def sleeping(db, *args, **kwargs):
        await db.execute(_SLEEP)
        return await original(db, *args, **kwargs)

    monkeypatch.setattr(module, function, sleeping)


def _assert_query_timeout(resp) -> None:
    assert resp.status_code == 503, resp.text
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert "retry-after" not in resp.headers
    body = resp.json()
    assert body.get("code") == "query_timeout"
    assert body["detail"] == _READ_DETAIL


@pytest.fixture
async def points(test_db_session):
    dataset = await _create_test_table_and_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        with_features=3,
    )
    table_name = dataset.table_name
    yield dataset
    await _cleanup_table(test_db_session, table_name)


# ---------------------------------------------------------------------------
# Which limit a transaction gets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("api", "read", "anonymous", "write_ms", "read_ms", "anonymous_read_ms"),
    [
        (300, 60, 30, 300_000, 60_000, 30_000),
        (300, 20, 30, 300_000, 20_000, 20_000),
        (300, 60, 0, 300_000, 60_000, 60_000),
        (300, 0, 30, 300_000, 300_000, 30_000),
        (40, 60, 90, 40_000, 40_000, 40_000),
        (0, 60, 30, 0, 60_000, 30_000),
        (0, 0, 0, 0, 0, 0),
    ],
)
async def test_the_shortest_limit_that_applies_wins(
    monkeypatch, api, read, anonymous, write_ms, read_ms, anonymous_read_ms
):
    _set_limits(monkeypatch, statement=api, read=read, anonymous_read=anonymous)
    assert current_deadline_ms() == write_ms
    assert current_deadline_ms(snapshot=True) == read_ms
    bound = bound_every_read()
    await anext(bound)
    assert current_deadline_ms(snapshot=True) == anonymous_read_ms
    await anext(bound, None)


def test_reads_stop_after_sixty_seconds_by_default():
    assert type(settings).model_fields["db_read_timeout_seconds"].default == 60


async def _deadlines(factory) -> tuple[int, int]:
    """The limit a read request's transaction gets, and a write request's."""
    found = []
    for method in ("GET", "POST"):
        async with request_session(factory, _request(method)) as session:
            found.append(await session.scalar(_DEADLINE))
    return found[0], found[1]


async def test_only_a_snapshot_session_gets_the_read_limit(one_second_reads):
    assert await _deadlines(db_module.async_session) == (1_000, 300_000)


async def test_zero_leaves_reads_on_the_api_limit(one_second_reads, monkeypatch):
    _set_limits(monkeypatch, read=0)
    assert await _deadlines(db_module.async_session) == (300_000, 300_000)


async def test_the_read_limit_applies_without_an_api_limit(
    test_db_session, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    _set_limits(monkeypatch, statement=0, read=1, anonymous_read=0)
    engine = create_async_engine(settings.test_database_url)
    install_api_statement_timeout(engine)
    try:
        assert await _deadlines(async_sessionmaker(engine)) == (1_000, 0)
    finally:
        await engine.dispose()


async def test_the_read_limit_works_behind_an_external_pooler(
    test_db_session, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    monkeypatch.setattr(settings, "db_use_external_pooler", True)
    _set_limits(monkeypatch, read=1)
    assert "server_settings" not in settings.database_connect_args
    engine = create_async_engine(
        settings.test_database_url,
        poolclass=NullPool,
        connect_args=settings.database_connect_args,
    )
    install_api_statement_timeout(engine)
    try:
        assert await _deadlines(async_sessionmaker(engine)) == (1_000, 300_000)
    finally:
        await engine.dispose()


async def test_a_lifted_read_without_an_api_limit_keeps_the_roles_own(
    test_db_session, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.statement_timeout import lift_read_deadline

    _set_limits(monkeypatch, statement=0, read=1)
    # A connection setting stands in for ALTER ROLE ... SET: both are what
    # DEFAULT goes back to.
    engine = create_async_engine(
        settings.test_database_url,
        connect_args={"server_settings": {"statement_timeout": "7000"}},
    )
    install_api_statement_timeout(engine)
    try:
        async with request_session(
            async_sessionmaker(engine), _request("GET")
        ) as session:
            assert await session.scalar(_DEADLINE) == 1_000
            await lift_read_deadline(session)
            assert await session.scalar(_DEADLINE) == 7_000
    finally:
        await engine.dispose()


async def test_a_second_transaction_after_a_release_is_limited_again(
    one_second_reads,
):
    async with request_session(db_module.async_session, _request("GET")) as session:
        assert await session.scalar(_DEADLINE) == 1_000
        await release_for_wait(session)
        admit_next_snapshot(session)
        assert await session.scalar(_DEADLINE) == 1_000
        with pytest.raises(DBAPIError):
            await session.execute(_SLEEP)


# ---------------------------------------------------------------------------
# What a request answers
# ---------------------------------------------------------------------------


async def test_a_slow_signed_in_rows_read_answers_query_timeout(
    client, admin_auth_header, points, one_second_reads, monkeypatch
):
    _sleep_first(
        monkeypatch,
        "app.modules.catalog.datasets.domain.service_query",
        "_select_rows",
    )
    _assert_query_timeout(
        await client.get(f"/datasets/{points.id}/rows/", headers=admin_auth_header)
    )


@pytest.mark.parametrize(
    ("signed_in", "read", "anonymous"),
    [(True, 1, 30), (False, 1, 30), (False, 30, 1), (False, 0, 1)],
    ids=["signed in", "read shorter", "anonymous shorter", "read off"],
)
async def test_a_slow_stac_search_answers_query_timeout(
    client,
    admin_auth_header,
    one_second_reads,
    monkeypatch,
    signed_in,
    read,
    anonymous,
):
    _set_limits(monkeypatch, read=read, anonymous_read=anonymous)
    _sleep_first(monkeypatch, "app.standards.stac.router", "_execute_search")
    _assert_query_timeout(
        await client.post(
            "/stac/search",
            json={"limit": 1},
            headers=admin_auth_header if signed_in else None,
        )
    )


async def _save_a_search(client, headers):
    return await client.post(
        "/search/saved/",
        json={"name": f"slow {uuid.uuid4().hex[:8]}", "params": {}},
        headers=headers,
    )


async def test_a_slow_write_outlasts_the_read_limit(
    client, admin_auth_header, one_second_reads, monkeypatch
):
    _sleep_first(
        monkeypatch, "app.modules.catalog.search.router_saved", "create_saved_search"
    )
    resp = await _save_a_search(client, admin_auth_header)
    assert resp.status_code == 201, resp.text


async def test_a_write_past_the_api_limit_keeps_its_answer(
    client, admin_auth_header, one_second_reads, monkeypatch
):
    _set_limits(monkeypatch, statement=1)
    _sleep_first(
        monkeypatch, "app.modules.catalog.search.router_saved", "create_saved_search"
    )
    resp = await _save_a_search(client, admin_auth_header)
    assert resp.status_code == 503, resp.text
    assert "code" not in resp.json()
    assert (
        resp.json()["detail"]
        == "The database could not serve this request. Please retry."
    )


async def test_a_slow_dataset_export_outlasts_the_read_limit(
    client, admin_auth_header, points, one_second_reads, monkeypatch
):
    _sleep_first(monkeypatch, "app.processing.export.selection", "check_selection")
    resp = await client.get(
        f"/datasets/{points.id}/export?format=parquet", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    assert resp.content.startswith(b"PAR1")


# ---------------------------------------------------------------------------
# The quality score
# ---------------------------------------------------------------------------


def _record_limits(monkeypatch) -> list[tuple[str, int]]:
    """Record the limit in force at the write access check and at the recompute."""
    from app.modules.catalog.datasets.api import router_data
    from app.platform.extensions import get_catalog_port

    seen: list[tuple[str, int]] = []
    check = router_data.check_dataset_write_access

    async def checked(db, *args, **kwargs):
        seen.append(("access check", await db.scalar(_DEADLINE)))
        return await check(db, *args, **kwargs)

    async def scored(self, db, *args, **kwargs) -> dict:
        seen.append(("score", await db.scalar(_DEADLINE)))
        return {
            "overall": 50,
            "metadata_completeness": 50,
            "attribute_completeness": 50,
        }

    monkeypatch.setattr(router_data, "check_dataset_write_access", checked)
    monkeypatch.setattr(type(get_catalog_port()), "compute_quality_score", scored)
    return seen


@pytest.mark.parametrize(("api", "lifted_ms"), [(300, 300_000), (0, 0)])
async def test_a_refresh_gets_the_api_limit_after_the_access_check(
    client,
    test_db_session,
    admin_auth_header,
    one_second_reads,
    monkeypatch,
    api,
    lifted_ms,
):
    _set_limits(monkeypatch, statement=api)
    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    seen = _record_limits(monkeypatch)
    resp = await client.get(
        f"/datasets/{dataset.id}/validate/?refresh=true", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    assert seen[:2] == [("access check", 1_000), ("score", lifted_ms)]


async def test_a_refused_refresh_never_gets_the_api_limit(
    client, test_db_session, admin_auth_header, one_second_reads, monkeypatch
):
    headers, _ = await create_user(client, admin_auth_header, "viewer")
    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    seen = _record_limits(monkeypatch)
    resp = await client.get(
        f"/datasets/{dataset.id}/validate/?refresh=true", headers=headers
    )
    assert resp.status_code == 403, resp.text
    assert seen == [("access check", 1_000)]


async def test_a_first_read_of_a_missing_score_keeps_the_read_limit(
    client, test_db_session, admin_auth_header, one_second_reads, monkeypatch
):
    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    seen = _record_limits(monkeypatch)
    resp = await client.get(
        f"/datasets/{dataset.id}/validate/", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    assert seen == [("score", 1_000)]


async def test_a_timed_out_quality_query_stores_no_score_for_its_component(
    client, test_db_session, admin_auth_header, one_second_reads
):
    from app.modules.catalog.datasets.domain.models import Dataset

    view = f"slow_{uuid.uuid4().hex[:12]}"
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{view} AS SELECT 1 AS gid, "
            "ST_SetSRID(ST_MakePoint(0, 0), 4326) AS geom, "
            "(pg_sleep(1.5) IS NULL)::text AS val"
        )
    )
    await test_db_session.commit()
    dataset = await create_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        table_name=view,
        geometry_type="Point",
        column_info=[{"name": "val", "type": "text"}],
    )
    dataset_id = dataset.id
    try:
        resp = await client.get(
            f"/datasets/{dataset_id}/validate/", headers=admin_auth_header
        )
        stored = await test_db_session.scalar(
            select(Dataset.quality_detail)
            .where(Dataset.id == dataset_id)
            .execution_options(populate_existing=True)
        )
    finally:
        await test_db_session.execute(text(f"DROP VIEW data.{view}"))
        await test_db_session.commit()
    assert resp.status_code == 200, resp.text
    score = resp.json()["quality_score"]
    assert score["geometry_validity"] is None
    assert score["attribute_completeness"] is None
    # Metadata (30) and CRS (15) carry the whole score between them.
    assert score["overall"] == round(
        score["metadata_completeness"] * (30 / 45) + 100 * (15 / 45)
    )
    assert stored == score


# ---------------------------------------------------------------------------
# An AI chat's search tool
# ---------------------------------------------------------------------------


async def test_a_search_tool_that_times_out_ends_the_chat_reply(
    client, admin_auth_header, one_second_reads, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.modules.auth.models import User
    from app.platform.extensions import get_processing_port
    from app.processing.ai import streaming
    from app.processing.ai.openai_conversation import Round, StreamDelta, ToolCall

    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    port = get_processing_port()
    search = type(port).search_datasets

    async def slow_search(self, db, *args, **kwargs):
        await db.execute(_SLEEP)
        return await search(self, db, *args, **kwargs)

    call = ToolCall(id="1", name="search_datasets", arguments=json.dumps({"q": "x"}))
    rounds = iter(
        [
            Round(tool_calls=[call], finish_reason="tool_calls"),
            Round(text="Nothing found.", finish_reason="stop"),
        ]
    )

    async def model_reply():
        round_ = next(rounds)
        for tool_call in round_.tool_calls:
            yield StreamDelta(tool_name=tool_call.name)
        yield round_

    monkeypatch.setattr(type(port), "search_datasets", slow_search)
    monkeypatch.setattr(
        streaming,
        "open_conversation",
        lambda *a, **kw: SimpleNamespace(
            stream=model_reply, add_tool_results=lambda *_: None
        ),
    )
    monkeypatch.setattr(streaming, "record_token_usage", AsyncMock())
    monkeypatch.setattr(
        streaming, "resolve_provider", AsyncMock(return_value=("offline", "m", {}))
    )
    monkeypatch.setattr(
        streaming,
        "get_ai_provider",
        lambda _: SimpleNamespace(
            stream_chat_events=lambda **kwargs: streaming._stream_openai_chat(
                client=None, **kwargs
            )
        ),
    )
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        events = [
            event
            async for event in streaming.stream_chat_edit(
                session, user, {"viewer"}, "find x", [], port=port
            )
        ]
        assert [event["type"] for event in events] == ["tool_start", "error"]
        assert "pg_sleep" not in events[-1]["message"]
        # The chat's own session is still usable.
        assert await session.scalar(text("SELECT 1")) == 1
