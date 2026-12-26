"""The catalog's Needs attention filter on /search/datasets/.

It lists only datasets the caller can edit, inside what the caller can already
see, and each result names why it is listed.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import DateTime, String, false, func, literal, select, text
from sqlalchemy.orm import selectinload

from app.modules.auth.models import User
from app.modules.catalog import authorization
from app.modules.catalog.authorization import (
    apply_visibility_filter,
    check_dataset_write_access,
    dataset_write_clause,
    get_user_roles,
)
from app.modules.catalog.collections.models import CollectionDataset
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGrant,
    Record,
)
from app.modules.catalog.datasets.domain.source_freshness import (
    DUE,
    FRESH,
    FREQUENCY_PERIOD_DAYS,
    OVERDUE,
    UNKNOWN,
    compute_source_freshness,
    source_freshness_sql,
)
from app.modules.catalog.search.attention import needs_attention_clause
from app.platform.dataset_origin import classify_origin
from app.platform.extensions import DefaultPermissionExtension
from app.platform.refresh.models import DatasetRefreshRun
from tests.factories import (
    create_collection_via_api,
    create_dataset,
    create_user,
    get_user_id,
)
from tests.test_dataset_group_grants import _grant, _new_group

NOW = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)
_SECOND = timedelta(seconds=1)


def _days(n: int) -> timedelta:
    return timedelta(days=n)


# (last_refreshed_at, update_frequency, source_format, record_type)
_FRESHNESS_CASES = [
    pytest.param(NOW - _days(800), None, "geojson", None, id="null-frequency"),
    pytest.param(None, "daily", "geojson", None, id="never-refreshed"),
    pytest.param(NOW - _days(800), "asNeeded", "geojson", None, id="unscheduled"),
    pytest.param(NOW - _days(800), "bogus", "geojson", None, id="unrecognised"),
    pytest.param(
        NOW - _days(800), "annually", "created", None, id="created-origin-is-unknown"
    ),
    pytest.param(
        NOW - _days(800),
        "annually",
        "created",
        "vrt_dataset",
        id="vrt-has-no-origin-so-is-refreshable",
    ),
    pytest.param(NOW - _days(800), "annually", None, None, id="registered-postgis"),
    pytest.param(NOW - _days(800), "annually", "wfs", None, id="service"),
    pytest.param(NOW - _days(800), "annually", "stac", None, id="stac"),
    pytest.param(NOW, "daily", "geojson", None, id="just-refreshed"),
    # A naive-looking span across a DST change: the interval comparison must
    # not depend on the session's time zone.
    pytest.param(
        datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc),
        "monthly",
        "geojson",
        None,
        id="across-dst",
    ),
]
for _frequency, _period in FREQUENCY_PERIOD_DAYS.items():
    for _label, _age in (
        ("one-period", _days(_period)),
        ("one-period-plus-1s", _days(_period) + _SECOND),
        ("two-periods", _days(_period * 2)),
        ("two-periods-plus-1s", _days(_period * 2) + _SECOND),
    ):
        _FRESHNESS_CASES.append(
            pytest.param(
                NOW - _age, _frequency, "geojson", None, id=f"{_frequency}-{_label}"
            )
        )


@pytest.mark.parametrize(
    ("last_refreshed_at", "update_frequency", "source_format", "record_type"),
    _FRESHNESS_CASES,
)
async def test_sql_and_python_source_freshness_agree(
    test_db_session,
    last_refreshed_at: datetime | None,
    update_frequency: str | None,
    source_format: str | None,
    record_type: str | None,
) -> None:
    expected = compute_source_freshness(
        last_refreshed_at,
        update_frequency,
        NOW,
        origin=classify_origin(source_format, record_type),
    )
    # Not UTC, so a calendar-day subtraction would drift across the DST change.
    await test_db_session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
    actual = await test_db_session.scalar(
        select(
            source_freshness_sql(
                literal(last_refreshed_at, DateTime(timezone=True)),
                literal(update_frequency, String),
                literal(source_format, String),
                literal(record_type, String),
                literal(NOW, DateTime(timezone=True)),
            )
        )
    )
    assert actual == expected


def test_the_boundary_cases_cover_every_answer() -> None:
    """The table above is only a check if it reaches all four answers."""
    answers = {
        compute_source_freshness(
            case.values[0],
            case.values[1],
            NOW,
            origin=classify_origin(case.values[2], case.values[3]),
        )
        for case in _FRESHNESS_CASES
    }
    assert answers == {FRESH, DUE, OVERDUE, UNKNOWN}


async def _identity(session, user_id) -> User:
    return await session.scalar(select(User).where(User.id == uuid.UUID(str(user_id))))


async def _loaded(session, dataset_id) -> Dataset:
    return await session.scalar(
        select(Dataset)
        .options(selectinload(Dataset.record))
        .where(Dataset.id == dataset_id)
        .execution_options(populate_existing=True)
    )


async def _guard_admits(session, dataset: Dataset, user: User) -> bool:
    try:
        await check_dataset_write_access(session, dataset, dataset.id, user)
    except HTTPException:
        return False
    return True


async def _sql_admits(session, dataset: Dataset, user: User | None) -> bool:
    roles = await get_user_roles(session, user) if user is not None else set()
    stmt = apply_visibility_filter(
        select(Dataset.id)
        .join(Record, Dataset.record_id == Record.id)
        .where(Dataset.id == dataset.id),
        user,
        roles,
        Record,
        DatasetGrant,
    ).where(dataset_write_clause(user, roles, Record))
    return (await session.scalar(stmt)) is not None


async def test_write_clause_agrees_with_the_write_guard(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    session = test_db_session
    _, owner_id = await create_user(client, admin_auth_header, "editor")
    _, other_id = await create_user(client, admin_auth_header, "editor")
    _, member_id = await create_user(client, admin_auth_header, "viewer")
    admin_id = await get_user_id(session, "admin")
    owner_uuid = uuid.UUID(owner_id)
    datasets = {
        "public": await create_dataset(session, created_by=owner_uuid),
        "private": await create_dataset(
            session, created_by=owner_uuid, visibility="private"
        ),
        "restricted": await create_dataset(
            session, created_by=owner_uuid, visibility="restricted"
        ),
        "draft": await create_dataset(
            session, created_by=owner_uuid, record_status="draft"
        ),
        "ownerless": await create_dataset(session, created_by=None),
    }
    group_id = await _new_group(client, admin_auth_header, [member_id])
    await _grant(session, datasets["restricted"].id, group_id)

    callers = {
        "owner": owner_id,
        "admin": admin_id,
        "other": other_id,
        "group member": member_id,
    }
    seen: dict[tuple[str, str], bool] = {}
    for caller, user_id in callers.items():
        user = await _identity(session, user_id)
        for kind, dataset in datasets.items():
            loaded = await _loaded(session, dataset.id)
            guard = await _guard_admits(session, loaded, user)
            sql = await _sql_admits(session, loaded, user)
            assert sql == guard, (caller, kind)
            seen[caller, kind] = guard
    for kind, dataset in datasets.items():
        assert await _sql_admits(session, dataset, None) is False, kind

    # The comparison is only worth something if both answers occur.
    assert seen["owner", "private"] and seen["admin", "ownerless"]
    assert not seen["other", "public"] and not seen["group member", "restricted"]
    assert not seen["owner", "ownerless"]


# ---------------------------------------------------------------------------
# The filter over HTTP
# ---------------------------------------------------------------------------


def _org() -> str:
    return f"Attention Org {uuid.uuid4().hex[:8]}"


async def _listed(client: AsyncClient, org: str, headers: dict | None, **extra):
    resp = await client.get(
        "/search/datasets/",
        params={"source_organization": org, "limit": 50, **extra},
        headers=headers or {},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _type_counts(
    client: AsyncClient, org: str, headers: dict | None, **extra
) -> dict[str, int]:
    resp = await client.get(
        "/search/facets/",
        params={"source_organization": org, **extra},
        headers=headers or {},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["record_type"]


def _reasons(body: dict) -> dict[str, list[str] | None]:
    return {
        f["properties"]["title"]: f["properties"]["attention_reasons"]
        for f in body["features"]
    }


async def _run(session, dataset_id, status: str, started_at: datetime) -> None:
    session.add(
        DatasetRefreshRun(
            dataset_id=dataset_id,
            origin_kind="upload",
            trigger="manual",
            status=status,
            started_at=started_at,
            finished_at=None if status in ("pending", "running") else started_at,
        )
    )
    await session.commit()


@pytest.fixture
async def owner(client: AsyncClient, admin_auth_header: dict):
    return await create_user(client, admin_auth_header, "editor")


async def test_each_reason_and_their_combination(
    client: AsyncClient, test_db_session, owner
) -> None:
    session = test_db_session
    headers, owner_id = owner
    org = _org()
    now = datetime.now(timezone.utc)

    async def make(name: str, **kwargs) -> Dataset:
        return await create_dataset(
            session,
            created_by=uuid.UUID(owner_id),
            name=name,
            source_organization=org,
            **kwargs,
        )

    missing = await make("missing")
    missing.source_health = "missing"
    inaccessible = await make("inaccessible")
    inaccessible.source_health = "inaccessible"
    overdue = await make("overdue", update_frequency="daily")
    overdue.last_refreshed_at = now - timedelta(days=3)
    due = await make("due", update_frequency="daily")
    due.last_refreshed_at = now - timedelta(hours=36)
    healthy = await make("healthy", update_frequency="daily")
    healthy.source_health = "healthy"
    healthy.last_refreshed_at = now
    failed = await make("failed")
    blocked = await make("blocked")
    recovered = await make("recovered")
    retrying = await make("retrying")
    combined = await make("combined", update_frequency="weekly")
    combined.source_health = "missing"
    combined.last_refreshed_at = now - timedelta(days=30)
    await session.commit()

    await _run(session, failed.id, "failed", now - timedelta(hours=1))
    await _run(session, blocked.id, "blocked", now - timedelta(hours=1))
    # Only the latest run counts: a later success clears an earlier failure,
    # and a run still in flight hasn't ended at all.
    await _run(session, recovered.id, "failed", now - timedelta(hours=2))
    await _run(session, recovered.id, "succeeded", now - timedelta(hours=1))
    await _run(session, retrying.id, "failed", now - timedelta(hours=2))
    await _run(session, retrying.id, "running", now - timedelta(hours=1))
    await _run(session, combined.id, "failed", now - timedelta(hours=1))

    body = await _listed(client, org, headers, needs_attention="true")
    assert _reasons(body) == {
        "missing": ["source_missing"],
        "inaccessible": ["source_inaccessible"],
        "overdue": ["source_overdue"],
        "failed": ["refresh_failed"],
        "blocked": ["refresh_blocked"],
        "combined": ["source_missing", "source_overdue", "refresh_failed"],
    }
    assert body["numberMatched"] == 6
    assert "needs_attention=true" in next(
        link["href"] for link in body["links"] if link["rel"] == "self"
    )

    # Without the filter, and on OGC API Records, the listing is unchanged:
    # everything, and no attention_reasons key at all.
    plain = await _listed(client, org, headers)
    assert plain["numberMatched"] == 10
    records = await client.get(
        "/collections/datasets/items",
        params={"source_organization": org, "limit": 50},
        headers=headers,
    )
    assert records.status_code == 200, records.text
    assert len(records.json()["features"]) == 10
    item = await client.get(
        f"/collections/datasets/items/{combined.id}", headers=headers
    )
    assert item.status_code == 200, item.text
    for props in [
        *(f["properties"] for f in plain["features"]),
        *(f["properties"] for f in records.json()["features"]),
        item.json()["properties"],
    ]:
        assert "attention_reasons" not in props


async def test_lists_no_collections_with_a_text_query(
    client: AsyncClient, test_db_session, owner
) -> None:
    session = test_db_session
    headers, owner_id = owner
    token = f"attn{uuid.uuid4().hex[:10]}"
    dataset = await create_dataset(
        session, created_by=uuid.UUID(owner_id), name=f"{token} roads"
    )
    dataset.source_health = "missing"
    await session.commit()
    await create_collection_via_api(client, headers, name=f"{token} collection")

    def types(body: dict) -> list[str]:
        return [f["properties"]["record_type"] for f in body["features"]]

    plain = await client.get("/search/datasets/", params={"q": token}, headers=headers)
    assert "collection" in types(plain.json())

    body = await client.get(
        "/search/datasets/",
        params={"q": token, "needs_attention": "true"},
        headers=headers,
    )
    assert types(body.json()) == ["vector_dataset"]
    assert body.json()["numberMatched"] == 1


async def test_lists_only_datasets_the_caller_can_edit(
    client: AsyncClient, admin_auth_header: dict, test_db_session, owner
) -> None:
    session = test_db_session
    owner_headers, owner_id = owner
    editor_headers, _ = await create_user(client, admin_auth_header, "editor")
    member_headers, member_id = await create_user(client, admin_auth_header, "viewer")
    org = _org()
    public = await create_dataset(
        session,
        created_by=uuid.UUID(owner_id),
        name="public",
        source_organization=org,
    )
    restricted = await create_dataset(
        session,
        created_by=uuid.UUID(owner_id),
        name="restricted",
        visibility="restricted",
        source_organization=org,
    )
    for dataset in (public, restricted):
        dataset.source_health = "inaccessible"
    await session.commit()
    group_id = await _new_group(client, admin_auth_header, [member_id])
    await _grant(session, restricted.id, group_id)

    # Each caller can see the datasets, so an empty filtered list means the
    # write rule removed them, not visibility.
    assert (await _listed(client, org, editor_headers))["numberMatched"] == 1
    assert (await _listed(client, org, member_headers))["numberMatched"] == 2
    assert (await _listed(client, org, None))["numberMatched"] == 1

    for headers in (editor_headers, member_headers, None):
        body = await _listed(client, org, headers, needs_attention="true")
        assert body["numberMatched"] == 0
        assert body["features"] == []

    for headers in (owner_headers, admin_auth_header):
        body = await _listed(client, org, headers, needs_attention="true")
        assert set(_reasons(body)) == {"public", "restricted"}


async def test_facet_counts_follow_the_filtered_list(
    client: AsyncClient, admin_auth_header: dict, test_db_session, owner
) -> None:
    session = test_db_session
    owner_headers, owner_id = owner
    reader_headers, _ = await create_user(client, admin_auth_header, "editor")
    org = _org()
    for name, record_type, health in (
        ("broken", "vector_dataset", "missing"),
        ("broken raster", "raster_dataset", "inaccessible"),
        ("healthy", "vector_dataset", "healthy"),
    ):
        dataset = await create_dataset(
            session,
            created_by=uuid.UUID(owner_id),
            name=name,
            source_organization=org,
            record_type=record_type,
        )
        dataset.source_health = health
    await session.commit()

    everything = {"vector_dataset": 2, "raster_dataset": 1}
    # The unfiltered call first, so a cached anonymous answer can't serve both.
    for headers in (owner_headers, admin_auth_header, reader_headers, None):
        assert await _type_counts(client, org, headers) == everything

    for headers in (owner_headers, admin_auth_header):
        counts = await _type_counts(client, org, headers, needs_attention="true")
        assert counts == {"vector_dataset": 1, "raster_dataset": 1}
    for headers in (reader_headers, None):
        assert await _type_counts(client, org, headers, needs_attention="true") == {}


async def test_facet_counts_add_up_to_the_results_for_every_other_filter(
    client: AsyncClient, admin_auth_header: dict, test_db_session, owner
) -> None:
    session = test_db_session
    headers, owner_id = owner
    org = _org()
    collection = await create_collection_via_api(
        client, admin_auth_header, name=f"{org} collection"
    )
    # The creation times stand one second apart, on both sides of a UTC midnight.
    midnight = datetime(2024, 3, 2, tzinfo=timezone.utc)
    for record_type, created_at, start, end, member in (
        ("vector_dataset", midnight - _SECOND, 2019, 2021, True),
        ("raster_dataset", midnight - _SECOND, 2020, 2022, False),
        ("vector_dataset", midnight, 2020, 2024, False),
        ("table", midnight, 2021, 2025, True),
    ):
        dataset = await create_dataset(
            session,
            created_by=uuid.UUID(owner_id),
            source_organization=org,
            record_type=record_type,
            created_at=created_at,
            temporal_start=date(start, 1, 1),
            temporal_end=date(end, 12, 31),
        )
        if member:
            session.add(
                CollectionDataset(
                    collection_id=uuid.UUID(collection["id"]), dataset_id=dataset.id
                )
            )
    await session.commit()

    everything = {"vector_dataset": 2, "raster_dataset": 1, "table": 1}
    for caller in (headers, None):
        # The unfiltered call first, so a cached anonymous answer can't serve
        # the filtered ones.
        assert await _type_counts(client, org, caller) == everything
        for params, expected in (
            ({"collection_id": collection["id"]}, {"vector_dataset": 1, "table": 1}),
            ({"date_from": "2024-03-02"}, {"vector_dataset": 1, "table": 1}),
            ({"date_to": "2024-03-01"}, {"vector_dataset": 1, "raster_dataset": 1}),
            (
                {"vintage_start": "2020-01-01"},
                {"vector_dataset": 1, "raster_dataset": 1, "table": 1},
            ),
            ({"vintage_end": "2024-12-31"}, {"vector_dataset": 2, "raster_dataset": 1}),
        ):
            counts = await _type_counts(client, org, caller, **params)
            listed = await _listed(client, org, caller, **params)
            assert counts == expected, params
            assert sum(counts.values()) == listed["numberMatched"], params


async def test_never_widens_what_the_caller_can_see(
    client: AsyncClient, test_db_session, owner, monkeypatch
) -> None:
    """A permission extension that hides a dataset hides it here too."""
    session = test_db_session
    headers, owner_id = owner
    org = _org()
    dataset = await create_dataset(
        session,
        created_by=uuid.UUID(owner_id),
        name="hidden",
        source_organization=org,
    )
    dataset.source_health = "missing"
    await session.commit()
    assert _reasons(await _listed(client, org, headers, needs_attention="true")) == {
        "hidden": ["source_missing"]
    }

    class _HidesEverything(DefaultPermissionExtension):
        def filter_visible(self, stmt, user, user_roles, record_cls, grant_cls=None):  # type: ignore[no-untyped-def]
            return stmt.where(false())

    monkeypatch.setattr(
        authorization, "get_permission_extension", lambda: _HidesEverything()
    )
    body = await _listed(client, org, headers, needs_attention="true")
    assert body["features"] == []
    assert await _type_counts(client, org, headers, needs_attention="true") == {}


async def test_latest_run_lookup_reads_one_index_entry_per_dataset(
    test_db_session,
) -> None:
    session = test_db_session
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    stmt = (
        select(func.count())
        .select_from(Dataset)
        .join(Record, Dataset.record_id == Record.id)
        .where(needs_attention_clause(SimpleNamespace(id=uuid.uuid4()), {"admin"}))
    )
    conn = await session.connection()
    compiled = stmt.compile(
        dialect=conn.dialect, compile_kwargs={"render_postcompile": True}
    )
    result = await conn.exec_driver_sql(
        f"EXPLAIN {compiled}",
        tuple(compiled.params[name] for name in compiled.positiontup),
    )
    plan = "\n".join(result.scalars())
    assert "ix_dataset_refresh_runs_dataset_started" in plan, plan
    assert "Limit" in plan, plan
