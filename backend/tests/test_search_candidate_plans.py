"""Catalog query plans and the cutoffs that affect search results."""

import uuid

import pytest
from sqlalchemy import select, text

from app.modules.catalog.datasets.domain.models import Dataset, Record, RecordKeyword
from app.modules.catalog.search import service, service_semantic
from app.processing.embeddings.models import RecordEmbedding


@pytest.mark.anyio
async def test_lexical_candidate_plan_can_use_the_expression_indexes(test_db_session):
    # On small tables PostgreSQL can prefer a sequential scan or a full
    # index-only scan of uq_record_keyword even when the GIN indexes match.
    session = test_db_session
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    await session.execute(text("SET LOCAL enable_indexonlyscan = off"))
    clause, _ = service._build_text_filter("quartzsignal")
    conn = await session.connection()
    compiled = select(Record.id).where(clause).compile(dialect=conn.dialect)
    result = await conn.exec_driver_sql(
        f"EXPLAIN {compiled}",
        tuple(compiled.params[name] for name in compiled.positiontup),
    )
    plan = "\n".join(result.scalars())
    for index in (
        "idx_records_search_vector",
        "ix_records_simple_search_vector",
        "ix_records_title_trgm",
        "ix_records_summary_trgm",
        "ix_record_keywords_search_vector",
        "ix_record_keywords_keyword_trgm",
        "ix_record_contacts_search_vector",
        "ix_record_contacts_trgm",
        "ix_record_translations_simple_search_vector",
    ):
        assert index in plan, plan


@pytest.mark.anyio
@pytest.mark.parametrize("reverse", [False, True])
async def test_tied_facets_have_stable_cutoffs(test_db_session, reverse):
    session = test_db_session
    slug = uuid.uuid4().hex
    numbers = list(range(81, 136))
    for number in reversed(numbers) if reverse else numbers:
        label = f"item{number:03}"
        record = Record(
            title=slug,
            visibility="public",
            record_status="published",
            source_organization=label,
            keywords=[RecordKeyword(keyword=label, keyword_type="theme")],
            dataset=Dataset(table_name=f"ds_{slug}_{number}", srid=number),
        )
        session.add(record)
    await session.flush()
    if reverse:
        await session.execute(text("SET LOCAL enable_hashagg = off"))
    counts = await service.get_facet_counts(
        session, None, set(), service.SearchFilters(q=slug), embedding=None
    )
    labels = [f"item{i:03}" for i in numbers]
    assert [r["value"] for r in counts["keywords"]] == labels[:20]
    assert [r["value"] for r in counts["source_organization"]] == labels[:50]
    assert [r["value"] for r in counts["srid"]] == [str(i) for i in numbers[:50]]


@pytest.mark.anyio
async def test_semantic_gate_stops_after_first_excess_usable_row(
    test_db_session, monkeypatch
):
    session = test_db_session
    monkeypatch.setattr(service_semantic, "_EXACT_SEMANTIC_COUNT_MAX_ROWS", 2)
    model = uuid.uuid4().hex
    vector = [1.0] + [0.0] * 1535
    embedding = service_semantic.QueryEmbedding((model, 1536, None, "active"), vector)
    filters = service.SearchFilters(q="habitat")
    execute = session.execute
    counts = []

    async def capture_count(statement, *args, **kwargs):
        result = await execute(statement, *args, **kwargs)
        if getattr(statement, "is_select", False) and "count(" in str(statement):
            frozen = result.freeze()
            counts.append(frozen().scalar_one())
            return frozen()
        return result

    monkeypatch.setattr(session, "execute", capture_count)
    for fingerprint in ("another", None, "active", "active", "active"):
        session.add(
            RecordEmbedding(
                record=Record(title="wetland"),
                embedding=vector,
                model_name=model,
                config_fingerprint=fingerprint,
                content_hash=uuid.uuid4().hex,
            )
        )
        await session.flush()
        if fingerprint == "another":
            continue
        arm = await service_semantic.resolve_semantic_arm(
            session, filters, select(Record.id), depth=1, embedding=embedding
        )
        assert arm is not None
        assert arm.exact == (len(counts) <= 2)
    assert counts == [1, 2, 3, 3]
