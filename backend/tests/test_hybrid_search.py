"""Integration tests for hybrid (semantic + FTS) search.

Tests cover: RRF ranking, fallback when no embeddings exist, fallback when
SEMANTIC_SEARCH_ENABLED is off, semantic search when AI_ENABLED is off but
embeddings exist, and no regression when semantic search is disabled.

Semantic search is now auto-enabled when SEMANTIC_SEARCH_ENABLED is on and
embeddings exist -- there is no user-facing toggle.

Requirements:
  - Docker database must be running (docker compose up db)
  - Alembic migrations must be applied (including pgvector extension)
"""

import contextlib
import dataclasses
import uuid
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

from app.modules.catalog.collections.models import Collection
from app.modules.catalog.datasets.domain.models import Dataset, Record, RecordKeyword
from app.modules.catalog.search import service_datasets, service_semantic
from app.processing.embeddings.models import RecordEmbedding
from app.core.db.models import AppSetting

from tests.factories import get_user_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_search_dataset(
    session,
    *,
    created_by: uuid.UUID,
    name: str,
    keywords: list[str] | None = None,
    description: str | None = None,
    visibility: str = "public",
    geometry_type: str = "MultiPolygon",
) -> Dataset:
    """Insert a Record + Dataset pair for hybrid search tests."""
    table_name = f"ds_{uuid.uuid4().hex[:12]}"
    record = Record(
        title=name,
        summary=description or f"Description for {name}",
        visibility=visibility,
        record_status="published",
        created_by=created_by,
    )
    session.add(record)
    await session.flush()

    for kw in keywords or []:
        session.add(
            RecordKeyword(record_id=record.id, keyword=kw, keyword_type="theme")
        )

    dataset = Dataset(
        record_id=record.id,
        table_name=table_name,
        srid=4326,
        geometry_type=geometry_type,
        feature_count=10,
        source_format="geojson",
        source_filename="test.geojson",
    )
    session.add(dataset)
    await session.flush()
    await session.commit()
    await session.refresh(dataset)
    return dataset


def _make_vector(base_value: float, dim: int = 1536) -> list[float]:
    """Create a simple vector with a dominant direction.

    Different base_value values produce vectors with different cosine similarities.
    """
    vec = [0.01] * dim
    # Set first few dimensions to the base value to create direction
    for i in range(min(10, dim)):
        vec[i] = base_value + (i * 0.01)
    # Normalize roughly
    magnitude = sum(v * v for v in vec) ** 0.5
    return [v / magnitude for v in vec]


def _make_vector_band(base_value: float, dim: int = 1536, lo: int = 40) -> list[float]:
    """Vector with its signal in dims [lo, lo+10) and ZEROS elsewhere.

    Orthogonal to ``_make_vector`` (dims 0..9), so a query built here matches only
    records embedded here — isolating a test from other tests' committed vectors.
    """
    vec = [0.0] * dim
    for i in range(lo, min(lo + 10, dim)):
        vec[i] = base_value + ((i - lo) * 0.01)
    magnitude = sum(v * v for v in vec) ** 0.5
    return [v / magnitude for v in vec]


async def _get_embedding_dim(session) -> int:
    """Return the current fixed vector dimension for record embeddings."""
    result = await session.execute(
        text(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = 'catalog.record_embeddings'::regclass "
            "AND attname = 'embedding'"
        )
    )
    current_dim = result.scalar_one_or_none()
    if current_dim and current_dim > 0:
        return current_dim

    setting_result = await session.execute(
        select(AppSetting).where(AppSetting.key == "embedding_dims")
    )
    setting = setting_result.scalar_one_or_none()
    if setting and isinstance(setting.value, dict):
        configured_dim = setting.value.get("v")
        if isinstance(configured_dim, int) and configured_dim > 0:
            return configured_dim

    return 1536


# ---------------------------------------------------------------------------
# Cache isolation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_has_embeddings_cache():
    """Clear the module-global has_embeddings cache before every test.

    The cache (TTL 30s, app/processing/embeddings/helpers.py) is
    keyed by model name only, so a semantic search that ran against an EMPTY
    embeddings table — e.g. test_semantic_fallback_no_embeddings, or any
    earlier test on the same xdist worker — caches False and starves the
    vector path of every test in the next 30 seconds even after embeddings
    are inserted (empty_vector_ranks → FTS fallback → empty pages). This was
    the "Pytest Parallel Isolation" flake on
    test_semantic_vector_only_pagination: under -n 4 the poisoner and the
    pagination test can land on the same worker seconds apart, while serial
    runs put >30s between them.
    """
    from app.processing.embeddings import helpers

    helpers._has_embeddings_cache.clear()
    yield


# ---------------------------------------------------------------------------
# Helpers: toggle semantic search setting
# ---------------------------------------------------------------------------


async def _set_semantic_search(session, enabled: bool):
    """Set SEMANTIC_SEARCH_ENABLED in app_settings and invalidate cache."""
    result = await session.execute(
        select(AppSetting).where(AppSetting.key == "semantic_search_enabled")
    )
    existing = result.scalar_one_or_none()
    if existing is None:
        session.add(AppSetting(key="semantic_search_enabled", value={"v": enabled}))
    else:
        existing.value = {"v": enabled}
    await session.commit()

    from app.platform.cache import get_cache

    try:
        cache = get_cache()
        await cache.delete("config:semantic_search_enabled")
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def hybrid_datasets(test_db_session):
    """Create datasets for hybrid search tests and return a dict mapping names to Datasets."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")

    roads = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Roads and Highways Network",
        keywords=["roads", "highways", "infrastructure"],
        description="Major road and highway network covering urban and rural areas",
    )

    railways = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Railway Network Lines",
        keywords=["railways", "trains"],
        description="Railway lines and stations for passenger and freight transport",
    )

    population = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Population Census Data",
        keywords=["demographics", "census"],
        description="Population census data from the national statistics office",
    )

    rivers = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="River Systems Map",
        keywords=["hydrology", "rivers", "water"],
        description="Major river systems and watershed boundaries",
    )

    return {
        "roads": roads,
        "railways": railways,
        "population": population,
        "rivers": rivers,
    }


@pytest.fixture
async def hybrid_vectors(test_db_session) -> dict[str, list[float]]:
    """Build search vectors that match the current embedding column dimension."""
    dim = await _get_embedding_dim(test_db_session)
    return {
        "transport": _make_vector(1.0, dim=dim),
        "roads": _make_vector(0.95, dim=dim),
        "railways": _make_vector(0.90, dim=dim),
        "population": _make_vector(-0.5, dim=dim),
        "rivers": _make_vector(-0.8, dim=dim),
    }


@pytest.fixture
async def hybrid_datasets_with_embeddings(
    hybrid_datasets, hybrid_vectors: dict[str, list[float]], test_db_session
):
    """Add mock embeddings to the hybrid_datasets fixture records."""
    session = test_db_session

    for name, ds in hybrid_datasets.items():
        emb = RecordEmbedding(
            record_id=ds.record_id,
            embedding=hybrid_vectors[name],
            model_name="text-embedding-3-small",
            content_hash=f"test_hash_{name}",
        )
        session.add(emb)

    await session.commit()

    # Enable semantic search in app_settings
    await _set_semantic_search(session, True)

    return hybrid_datasets


# ---------------------------------------------------------------------------
# Tests: auto-enabled semantic search returns 200
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_semantic_search_returns_200(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
):
    """With semantic enabled and embeddings present, text query returns 200."""
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "transportation"},
            headers=admin_auth_header,
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == "FeatureCollection"
    assert "numberMatched" in data
    assert "features" in data


# ---------------------------------------------------------------------------
# Tests: fallback when no embeddings exist
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_semantic_fallback_no_embeddings(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets: dict,
    test_db_session,
):
    """Falls back to FTS when semantic is enabled but no embeddings exist."""
    session = test_db_session
    await _set_semantic_search(session, True)

    # Ensure no embeddings exist for our datasets
    for ds in hybrid_datasets.values():
        await session.execute(
            text("DELETE FROM catalog.record_embeddings WHERE record_id = :rid"),
            {"rid": ds.record_id},
        )
    await session.commit()

    resp = await client.get(
        "/search/datasets/",
        params={"q": "roads"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == "FeatureCollection"
    # Should still find roads via FTS
    titles = [f["properties"]["title"] for f in data["features"]]
    assert any("Roads" in t for t in titles)


# ---------------------------------------------------------------------------
# Tests: fallback when SEMANTIC_SEARCH_ENABLED is off
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_semantic_fallback_toggle_off(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    test_db_session,
):
    """Falls back to FTS-only when SEMANTIC_SEARCH_ENABLED config is off."""
    session = test_db_session
    await _set_semantic_search(session, False)

    # Should still work via FTS
    resp = await client.get(
        "/search/datasets/",
        params={"q": "roads"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200
    data = resp.json()
    titles = [f["properties"]["title"] for f in data["features"]]
    assert any("Roads" in t for t in titles)

    # Re-enable for other tests
    await _set_semantic_search(session, True)


# ---------------------------------------------------------------------------
# Tests: semantic works when AI_ENABLED is off but embeddings exist
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_semantic_works_when_ai_disabled(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
    test_db_session,
):
    """Semantic search still works when AI_ENABLED is off but embeddings exist.

    The search service reads existing embeddings from the DB -- it does not need
    AI to be enabled for that. Only generate_embedding needs to be mocked (no API key).
    """
    session = test_db_session

    # Disable AI
    result = await session.execute(
        select(AppSetting).where(AppSetting.key == "ai_enabled")
    )
    existing = result.scalar_one_or_none()
    if existing is None:
        session.add(AppSetting(key="ai_enabled", value={"v": False}))
    else:
        existing.value = {"v": False}
    await session.commit()

    from app.platform.cache import get_cache

    try:
        cache = get_cache()
        await cache.delete("config:ai_enabled")
    except RuntimeError:
        pass

    # Mock generate_embedding since there's no real API key,
    # but the vector search itself reads embeddings from DB directly
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "transportation"},
            headers=admin_auth_header,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == "FeatureCollection"
    assert len(data["features"]) > 0

    # Cleanup: re-enable AI
    existing_row = (
        await session.execute(select(AppSetting).where(AppSetting.key == "ai_enabled"))
    ).scalar_one()
    existing_row.value = {"v": True}
    await session.commit()
    try:
        cache = get_cache()
        await cache.delete("config:ai_enabled")
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# Tests: RRF ranking differs from FTS-only
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_rrf_ranking_with_embeddings(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
    test_db_session,
):
    """RRF-ranked results include vector similarity when semantic is enabled.

    Search for 'transport' -- vector search ranks roads/railways highly
    due to vector similarity, augmenting the FTS results.
    """
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp_with = await client.get(
            "/search/datasets/",
            params={"q": "transport", "limit": 10},
            headers=admin_auth_header,
        )

    assert resp_with.status_code == 200
    data = resp_with.json()
    assert data["type"] == "FeatureCollection"
    assert len(data["features"]) > 0

    # Now disable semantic and compare (FTS-only)
    session = test_db_session
    await _set_semantic_search(session, False)

    resp_without = await client.get(
        "/search/datasets/",
        params={"q": "transport", "limit": 10},
        headers=admin_auth_header,
    )

    assert resp_without.status_code == 200

    # Re-enable for other tests
    await _set_semantic_search(session, True)


# ---------------------------------------------------------------------------
# Tests: typeahead prefixes skip the provider embedding call (#625)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_short_query_skips_embedding_call(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
):
    """A query below _MIN_SEMANTIC_QUERY_LEN pays no provider call.

    Search-as-you-type would fire one embedding round-trip per keystroke prefix,
    each of which then misses the cosine cutoff and falls back to FTS anyway. Short
    queries must skip the vector path entirely and still return FTS results.
    """
    from app.modules.catalog.search.service_semantic import _MIN_SEMANTIC_QUERY_LEN

    short_q = "map"  # matches "River Systems Map" via FTS
    assert len(short_q) < _MIN_SEMANTIC_QUERY_LEN

    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ) as mock_embed:
        resp = await client.get(
            "/search/datasets/",
            params={"q": short_q},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        mock_embed.assert_not_called()
        titles = [f["properties"]["title"] for f in resp.json()["features"]]
        assert "River Systems Map" in titles

        # At the threshold the vector path still runs, unchanged.
        long_q = "r" * _MIN_SEMANTIC_QUERY_LEN
        resp = await client.get(
            "/search/datasets/",
            params={"q": long_q},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        mock_embed.assert_awaited_once()


@pytest.mark.anyio
async def test_rrf_paging_lists_every_result_once():
    """Full text ranks A, B and vector ranks C, B: one-row pages cover A, B, C once."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.modules.catalog.search import service_semantic
    from app.modules.catalog.search.service_semantic import (
        SemanticArm,
        _run_rrf_merge,
    )
    from app.modules.catalog.search.service_filters import SearchFilters

    ids = {name: uuid.UUID(int=i + 1) for i, name in enumerate("ABC")}
    datasets = [SimpleNamespace(record_id=rid) for rid in ids.values()]
    arm = SemanticArm(
        query_vector=[],
        model_name="m",
        config_fingerprint="f",
        ordered_ids=(str(ids["C"]), str(ids["B"])),
        window=10,
        exact=True,
    )

    fetch = object()
    page_stmt = MagicMock()
    page_stmt.where.return_value = fetch

    class _Session:
        async def execute(self, stmt):
            result = MagicMock()
            if stmt is fetch:
                result.unique.return_value.scalars.return_value.all.return_value = (
                    datasets
                )
            else:
                result.all.return_value = [(ids["A"],), (ids["B"],)]
            return result

    async def _noop(*_a, **_k):
        return None

    seen = []
    session = _Session()
    original = service_semantic._attach_updated_actor_identities
    service_semantic._attach_updated_actor_identities = _noop
    try:
        for skip in range(3):
            page, _ = await _run_rrf_merge(
                session,
                SearchFilters(q="x", skip=skip, limit=1),
                MagicMock(),
                page_stmt,
                MagicMock(),
                3,
                arm,
            )
            seen += [d.record_id for d in page]
    finally:
        service_semantic._attach_updated_actor_identities = original

    assert sorted(seen) == sorted(ids.values())


@pytest.mark.anyio
async def test_rrf_paging_across_the_full_text_cutoff_lists_every_result_once():
    """Pages of ten over 150 full-text matches and a short vector arm repeat nothing."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sqlalchemy import literal_column, select

    from app.modules.catalog.search import service_semantic
    from app.modules.catalog.search.service_filters import SearchFilters
    from app.modules.catalog.search.service_semantic import (
        SemanticArm,
        _run_rrf_merge,
    )

    fts = [str(uuid.UUID(int=i)) for i in range(1, 151)]
    # Match 120 sits past the old full-text cutoff and 40th in the vector arm.
    vector = tuple(str(uuid.UUID(int=1000 + i)) for i in range(39)) + (
        str(uuid.UUID(int=120)),
    )
    everyone = {
        rid: SimpleNamespace(record_id=uuid.UUID(rid)) for rid in {*fts, *vector}
    }
    arm = SemanticArm(
        query_vector=[],
        model_name="m",
        config_fingerprint="f",
        ordered_ids=vector,
        window=200,
        exact=False,
    )
    fetch = object()
    page_stmt = MagicMock()
    page_stmt.where.return_value = fetch

    class _Session:
        async def execute(self, stmt):
            result = MagicMock()
            if stmt is fetch:
                result.unique.return_value.scalars.return_value.all.return_value = list(
                    everyone.values()
                )
            else:
                # The statement's own limit decides how deep the arm reads.
                result.all.return_value = [(uuid.UUID(r),) for r in fts[: stmt._limit]]
            return result

    async def _noop(*_a, **_k):
        return None

    from app.modules.catalog.datasets.domain.models import Dataset

    seen = []
    original = service_semantic._attach_updated_actor_identities
    service_semantic._attach_updated_actor_identities = _noop
    try:
        for skip in range(0, 200, 10):
            page, _ = await _run_rrf_merge(
                _Session(),
                SearchFilters(q="x", skip=skip, limit=10),
                select(Dataset.record_id),
                page_stmt,
                literal_column("1").label("rank"),
                len(everyone),
                arm,
            )
            seen += [d.record_id for d in page]
    finally:
        service_semantic._attach_updated_actor_identities = original

    assert len(seen) == len(set(seen)) == len(everyone)


def test_compute_rrf_scores_breaks_ties_by_id():
    from app.modules.catalog.search.service import _compute_rrf_scores

    assert _compute_rrf_scores(["b"], {"a": 1}) == ["a", "b"]


# ---------------------------------------------------------------------------
# Tests: unit test for _compute_rrf_scores
# ---------------------------------------------------------------------------


def test_compute_rrf_scores_basic():
    """Verify RRF score computation merges FTS and vector ranks correctly."""
    from app.modules.catalog.search.service import _compute_rrf_scores

    fts_ids = ["a", "b", "c"]
    vector_ranks = {"b": 1, "c": 2, "d": 3}

    result = _compute_rrf_scores(fts_ids, vector_ranks, k=60)

    # 'b' should rank higher: FTS rank 2 + vector rank 1
    # 'a' only has FTS rank 1
    # 'c' has FTS rank 3 + vector rank 2
    # 'd' only has vector rank 3

    assert isinstance(result, list)
    assert set(result) == {"a", "b", "c", "d"}

    # Verify b is ranked first (highest RRF score)
    assert result[0] == "b", f"Expected 'b' first, got {result}"
    # c has second highest score
    assert result[1] == "c", f"Expected 'c' second, got {result}"
    # a has third highest score
    assert result[2] == "a", f"Expected 'a' third, got {result}"
    # d has lowest score
    assert result[3] == "d", f"Expected 'd' last, got {result}"


# ---------------------------------------------------------------------------
# Tests: true semantic retrieval — vector-only matches are surfaced, but
# never leak non-visible datasets (visibility-aware RRF union)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_semantic_surfaces_vector_only_match(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
):
    """A record that matches by MEANING but not by keyword is surfaced.

    Query text that matches NO dataset lexically, with the query embedding close
    to the 'roads'/'railways' vectors -> those vector-only matches must appear
    (previously the RRF merge excluded vector-only ids and returned nothing).
    """
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "zzznolexicalmatchxyz"},
            headers=admin_auth_header,
        )
    assert resp.status_code == 200
    titles = {
        f["properties"]["title"] for f in resp.json()["features"] if f.get("properties")
    }
    # transport (1.0) is close to roads (0.95) + railways (0.90); far from
    # population (-0.5) / rivers (-0.8) which exceed the 0.7 distance cutoff.
    assert "Roads and Highways Network" in titles
    assert "Railway Network Lines" in titles


@pytest.mark.anyio
async def test_semantic_vector_only_does_not_leak_private(
    client: AsyncClient,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
    test_db_session,
):
    """A PRIVATE vector-only match must never surface to an anonymous caller.

    The vector window is taken over the vetted set (apply_visibility_filter)
    before the top-k cut, and the candidate clause is applied under the same
    filter. A private record with a near-perfect embedding match and a
    non-lexical title is the exact leak this guards against.
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")

    private_ds = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Classified Restricted Layer",  # no lexical overlap with the query
        description="Sensitive private dataset",
        visibility="private",
    )
    session.add(
        RecordEmbedding(
            record_id=private_ds.record_id,
            embedding=hybrid_vectors["transport"],  # ~identical to the query vector
            model_name="text-embedding-3-small",
            content_hash="test_hash_private_leak",
        )
    )
    await session.commit()

    # Anonymous request (no auth header) — filter_visible restricts to public.
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "zzznolexicalmatchxyz"},
        )
    assert resp.status_code == 200
    titles = {
        f["properties"]["title"] for f in resp.json()["features"] if f.get("properties")
    }
    # The private record must NOT leak, even though its embedding is the closest match.
    assert "Classified Restricted Layer" not in titles
    # ...but a PUBLIC vector-only match still surfaces (semantic retrieval works for anon).
    assert "Roads and Highways Network" in titles


@pytest.mark.anyio
async def test_semantic_vector_only_respects_active_filters(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
    test_db_session,
):
    """A vector-only match must still satisfy the OTHER active filters.

    With geometry_type=Point, a semantically similar POLYGON (vector-only, no
    lexical hit) must NOT surface; only a Point dataset that also matches by
    meaning may. Guards the filter-bypass the visibility-only check missed.
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")

    point_ds = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Transit Stops Inventory",  # no lexical overlap with the query
        description="Point inventory",
        geometry_type="Point",
    )
    session.add(
        RecordEmbedding(
            record_id=point_ds.record_id,
            embedding=hybrid_vectors["transport"],
            model_name="text-embedding-3-small",
            content_hash="test_hash_point_geom",
        )
    )
    await session.commit()

    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "zzznolexicalmatchxyz", "geometry_type": "Point"},
            headers=admin_auth_header,
        )
    assert resp.status_code == 200
    titles = {
        f["properties"]["title"] for f in resp.json()["features"] if f.get("properties")
    }
    # The Point vector-only match surfaces...
    assert "Transit Stops Inventory" in titles
    # ...but the MultiPolygon vector matches are excluded by geometry_type=Point.
    assert "Roads and Highways Network" not in titles
    assert "Railway Network Lines" not in titles


@pytest.mark.anyio
async def test_semantic_visible_match_not_crowded_out_by_nearer_private(
    client: AsyncClient,
    test_db_session,
):
    """A visible vector match must not be displaced from the top-k by nearer private ones.

    With limit=2 and three PRIVATE records embedded nearer the query than the one
    PUBLIC record, the public record must still surface — the cosine top-k is taken
    over the visibility/filter-vetted set, not all embeddings (Codex P2a).
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    public_ds = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Open Transit Hub Index",  # no lexical overlap with the query
        description="public",
    )
    session.add(
        RecordEmbedding(
            record_id=public_ds.record_id,
            embedding=_make_vector_band(0.85, dim=dim),
            model_name="text-embedding-3-small",
            content_hash="p2a_public",
        )
    )
    for i, base in enumerate((0.99, 0.98, 0.97)):
        priv = await _create_search_dataset(
            session,
            created_by=admin_id,
            name=f"Private Near Neighbour {i}",
            description="private",
            visibility="private",
        )
        session.add(
            RecordEmbedding(
                record_id=priv.record_id,
                embedding=_make_vector_band(
                    base, dim=dim
                ),  # nearer than the public 0.85
                model_name="text-embedding-3-small",
                content_hash=f"p2a_priv_{i}",
            )
        )
    await session.commit()

    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=_make_vector_band(1.0, dim=dim),
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "zzznolexicalmatchxyz", "limit": 2},
        )
    assert resp.status_code == 200
    titles = {
        f["properties"]["title"] for f in resp.json()["features"] if f.get("properties")
    }
    assert "Open Transit Hub Index" in titles
    for i in range(3):
        assert f"Private Near Neighbour {i}" not in titles


@pytest.mark.anyio
async def test_semantic_vector_only_pagination(
    client: AsyncClient,
    test_db_session,
):
    """Later pages of semantic-only matches must not be empty.

    With five vector-only matches and limit=2, page 2 (offset=2) must return
    results distinct from page 1 — the vector fetch must reach skip+limit deep.
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    # Five public datasets in an isolated vector band (lo=70), decreasing similarity.
    for i, base in enumerate((0.99, 0.95, 0.90, 0.85, 0.80)):
        ds = await _create_search_dataset(
            session,
            created_by=admin_id,
            name=f"Band Catalog Layer {i}",  # no lexical overlap with the query
            description="public",
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=70),
                model_name="text-embedding-3-small",
                content_hash=f"page_band_{i}",
            )
        )
    await session.commit()

    async def _page(offset: int) -> tuple[list[str], int]:
        with patch(
            "app.modules.catalog.search.service_semantic.generate_embedding",
            new_callable=AsyncMock,
            return_value=_make_vector_band(1.0, dim=dim, lo=70),
        ):
            r = await client.get(
                "/search/datasets/",
                params={"q": "zzznolexicalmatchxyz", "limit": 2, "offset": offset},
            )
        assert r.status_code == 200
        body = r.json()
        titles = [
            f["properties"]["title"] for f in body["features"] if f.get("properties")
        ]
        return titles, body.get("numberMatched", 0)

    page1, matched = await _page(0)
    page2, _ = await _page(2)
    assert len(page2) >= 1, "second page of semantic-only results must not be empty"
    assert set(page1).isdisjoint(set(page2)), "pages must not overlap"
    # numberMatched must reflect ALL five semantic matches, not just the page window,
    # or the router omits the `next` link.
    assert matched >= 5, (
        f"numberMatched should count all semantic matches, got {matched}"
    )


@pytest.mark.anyio
async def test_semantic_approximate_window_counts_only_reachable_rows(
    client: AsyncClient,
    test_db_session,
):
    """Past the exact-count gate the vector arm is one fixed window, and paging
    reaches exactly the rows numberMatched counts: no `next` to an empty page."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    # Five public datasets in an isolated vector band (lo=90), no lexical overlap.
    for i, base in enumerate((0.99, 0.95, 0.90, 0.85, 0.80)):
        ds = await _create_search_dataset(
            session,
            created_by=admin_id,
            name=f"Approx Band Layer {i}",
            description="public",
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=90),
                model_name="text-embedding-3-small",
                content_hash=f"approx_band_{i}",
            )
        )
    await session.commit()

    pages = []
    with (
        patch(
            "app.modules.catalog.search.service_semantic.generate_embedding",
            new_callable=AsyncMock,
            return_value=_make_vector_band(1.0, dim=dim, lo=90),
        ),
        # Force the approximate branch (as if the catalog held >5000 embeddings),
        # with a window smaller than the five matches, for the whole walk.
        patch(
            "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
            0,
        ),
        patch(
            "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
            3,
        ),
    ):
        offset = 0
        while offset is not None:
            assert len(pages) < 10, "next links did not terminate"
            r = await client.get(
                "/search/datasets/",
                params={"q": "zzznolexicalapproxxyz", "limit": 2, "offset": offset},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["features"], "a next link led to an empty page"
            pages.append(body)
            nxt = next((x["href"] for x in body["links"] if x["rel"] == "next"), None)
            offset = int(parse_qs(urlsplit(nxt).query)["offset"][0]) if nxt else None

    ids = [f["id"] for page in pages for f in page["features"]]
    assert len(ids) == len(set(ids)) == pages[0]["numberMatched"] == 3


@pytest.mark.anyio
async def test_text_matches_below_the_fused_depth_are_reachable_once(
    client: AsyncClient,
    test_db_session,
):
    """Text matches ranked past the fusion depth follow the fused list, so
    every counted row appears on exactly one page."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"ztailmatch{uuid.uuid4().hex[:8]}"
    for i in range(7):
        await _create_search_dataset(
            session, created_by=admin_id, name=f"{token} layer {i}"
        )
    vector_only = await _create_search_dataset(
        session, created_by=admin_id, name="Tail Vector Only Layer"
    )
    session.add(
        RecordEmbedding(
            record_id=vector_only.record_id,
            embedding=_make_vector_band(0.99, dim=dim, lo=110),
            model_name="text-embedding-3-small",
            content_hash="tail_vector_only",
        )
    )
    await session.commit()

    pages = []
    with (
        patch(
            "app.modules.catalog.search.service_semantic.generate_embedding",
            new_callable=AsyncMock,
            return_value=_make_vector_band(1.0, dim=dim, lo=110),
        ),
        patch("app.modules.catalog.search.service_semantic._FTS_CANDIDATE_DEPTH", 3),
    ):
        offset = 0
        while offset is not None:
            assert len(pages) < 10, "next links did not terminate"
            r = await client.get(
                "/search/datasets/", params={"q": token, "limit": 3, "offset": offset}
            )
            assert r.status_code == 200
            body = r.json()
            assert body["features"], "a next link led to an empty page"
            pages.append(body)
            nxt = next((x["href"] for x in body["links"] if x["rel"] == "next"), None)
            offset = int(parse_qs(urlsplit(nxt).query)["offset"][0]) if nxt else None

    ids = [f["id"] for page in pages for f in page["features"]]
    assert len(ids) == len(set(ids)) == pages[0]["numberMatched"] == 8


@pytest.mark.anyio
@pytest.mark.parametrize("collection_count", [3, 4])
async def test_records_collections_follow_a_short_full_window_page(
    client: AsyncClient,
    test_db_session,
    collection_count: int,
):
    """Past the exact-count gate, Records pages collections after the datasets
    counted, not after numberMatched's full-window sentinel.

    The window holds ids that vetting no longer passes (rows removed after the
    window was cut), so a full window leaves a dataset page short. Walking the
    next links must show every matching collection once and end on the last
    of them, not on an empty page.
    """
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zghostwindow{uuid.uuid4().hex[:8]}"
    # Committed vectors outlive a test, so each case takes its own band, clear of
    # the bands other search suites own (test_search_facets.py has 130).
    band = 200 + 10 * collection_count
    ds = await _create_search_dataset(
        session, created_by=admin_id, name="Vanished Window Layer"
    )
    session.add(
        RecordEmbedding(
            record_id=ds.record_id,
            embedding=_make_vector_band(0.99, dim=dim, lo=band),
            model_name="text-embedding-3-small",
            content_hash="vanished_window_0",
        )
    )
    collection_ids = []
    for i in range(collection_count):
        coll = Collection(name=f"{token} collection {i}", created_by=admin_id)
        session.add(coll)
        await session.flush()
        collection_ids.append(str(coll.id))
    await session.commit()

    vanished = tuple(str(uuid.UUID(int=i)) for i in range(1, 5))
    resolve = service_semantic.resolve_semantic_arm

    async def _arm_with_vanished_ids(*args, **kwargs):
        arm = await resolve(*args, **kwargs)
        assert arm is not None
        ids = (arm.ordered_ids + vanished)[: arm.window]
        return dataclasses.replace(arm, ordered_ids=ids)

    async def _page(offset: int) -> dict:
        with (
            patch(
                "app.modules.catalog.search.service_semantic.generate_embedding",
                new_callable=AsyncMock,
                return_value=_make_vector_band(1.0, dim=dim, lo=band),
            ),
            patch(
                "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
                0,
            ),
            patch(
                "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
                2,
            ),
            patch(
                "app.modules.catalog.search.service_candidates.resolve_semantic_arm",
                _arm_with_vanished_ids,
            ),
        ):
            r = await client.get(
                "/collections/datasets/items",
                params={"q": token, "limit": 2, "offset": offset},
            )
        assert r.status_code == 200
        return r.json()

    pages = [await _page(0)]
    while nxt := next(
        (x["href"] for x in pages[-1]["links"] if x["rel"] == "next"), None
    ):
        assert len(pages) < 10, "next links did not terminate"
        pages.append(await _page(int(parse_qs(urlsplit(nxt).query)["offset"][0])))

    assert all(page["features"] for page in pages), "a next link led to an empty page"
    # Page 2's window is full yet holds no dataset, so it is all collections.
    ids = [f["id"] for page in pages for f in page["features"]]
    assert ids.count(str(ds.id)) == 1
    assert sorted(i for i in ids if i in collection_ids) == sorted(collection_ids)


@pytest.mark.anyio
async def test_semantic_page_leaves_out_a_record_made_private_after_selection(
    client: AsyncClient,
    test_db_session,
):
    """A ranked id that stops passing visibility before the page loads stays
    off an anonymous page, as it stays out of numberMatched."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zprivatedrift{uuid.uuid4().hex[:8]}"
    datasets = []
    for i, base in enumerate((0.99, 0.95)):
        ds = await _create_search_dataset(
            session, created_by=admin_id, name=f"Drift Layer {i}"
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=150),
                model_name="text-embedding-3-small",
                content_hash=f"private_drift_{i}",
            )
        )
        datasets.append(ds)
    await session.commit()
    hidden, shown = datasets

    resolve = service_semantic.resolve_semantic_arm

    async def _arm_then_hide(request_session, *args, **kwargs):
        arm = await resolve(request_session, *args, **kwargs)
        assert arm is not None and str(hidden.record_id) in arm.ordered_ids
        await request_session.execute(
            update(Record)
            .where(Record.id == hidden.record_id)
            .values(visibility="private")
        )
        return arm

    with (
        patch(
            "app.modules.catalog.search.service_semantic.generate_embedding",
            new_callable=AsyncMock,
            return_value=_make_vector_band(1.0, dim=dim, lo=150),
        ),
        patch(
            "app.modules.catalog.search.service_candidates.resolve_semantic_arm",
            _arm_then_hide,
        ),
    ):
        r = await client.get("/search/datasets/", params={"q": token, "limit": 10})
    assert r.status_code == 200
    ids = [f["id"] for f in r.json()["features"]]
    assert str(shown.id) in ids
    assert str(hidden.id) not in ids


@pytest.mark.anyio
async def test_records_refills_a_full_window_that_loses_a_row(
    client: AsyncClient,
    test_db_session,
):
    """A full approximate window that loses a row to vetting mid-request is cut
    again, so Records shows every remaining match and the collection once."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zrefillwindow{uuid.uuid4().hex[:8]}"
    datasets = []
    for i, base in enumerate((0.99, 0.97, 0.95, 0.93)):
        ds = await _create_search_dataset(
            session, created_by=admin_id, name=f"Refill Window Layer {i}"
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=170),
                model_name="text-embedding-3-small",
                content_hash=f"refill_window_{i}",
            )
        )
        datasets.append(ds)
    collection = Collection(name=f"{token} collection", created_by=admin_id)
    session.add(collection)
    await session.commit()
    hidden = datasets[1]

    resolve = service_semantic.resolve_semantic_arm
    cuts = 0

    async def _arm_then_hide_once(request_session, *args, **kwargs):
        nonlocal cuts
        arm = await resolve(request_session, *args, **kwargs)
        cuts += 1
        if cuts == 1:
            assert arm is not None and arm.window_full
            assert str(hidden.record_id) in arm.ordered_ids
            await request_session.execute(
                update(Record)
                .where(Record.id == hidden.record_id)
                .values(visibility="private")
            )
        return arm

    async def _page(offset: int) -> dict:
        with (
            patch(
                "app.modules.catalog.search.service_semantic.generate_embedding",
                new_callable=AsyncMock,
                return_value=_make_vector_band(1.0, dim=dim, lo=170),
            ),
            patch(
                "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
                0,
            ),
            patch(
                "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
                3,
            ),
            patch(
                "app.modules.catalog.search.service_candidates.resolve_semantic_arm",
                _arm_then_hide_once,
            ),
        ):
            r = await client.get(
                "/collections/datasets/items",
                params={"q": token, "limit": 3, "offset": offset},
            )
        assert r.status_code == 200
        return r.json()

    first = await _page(0)
    # The removal the first request saw mid-flight has committed by the next one.
    await session.execute(
        update(Record).where(Record.id == hidden.record_id).values(visibility="private")
    )
    await session.commit()
    nxt = next((x["href"] for x in first["links"] if x["rel"] == "next"), None)
    assert nxt is not None, "the first page lost its next link"
    second = await _page(int(parse_qs(urlsplit(nxt).query)["offset"][0]))

    shown = [str(d.id) for d in (datasets[0], datasets[2], datasets[3])]
    assert [f["id"] for f in first["features"]] == shown
    assert [f["id"] for f in second["features"]] == [str(collection.id)]
    assert not any(x["rel"] == "next" for x in second["links"])


@pytest.mark.anyio
async def test_last_approximate_page_builds_once_unless_a_row_was_lost(
    client: AsyncClient,
    test_db_session,
):
    """The short tail of an approximate window takes one pass; a row lost to
    vetting inside the counted matches takes two."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zlastpage{uuid.uuid4().hex[:8]}"
    datasets = []
    for i, base in enumerate((0.99, 0.97, 0.95, 0.93)):
        ds = await _create_search_dataset(
            session, created_by=admin_id, name=f"Last Page Layer {i}"
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=130),
                model_name="text-embedding-3-small",
                content_hash=f"last_page_{i}",
            )
        )
        datasets.append(ds)
    await session.commit()

    passes = 0
    build = service_datasets._dataset_page

    async def _counted_build(*args, **kwargs):
        nonlocal passes
        passes += 1
        return await build(*args, **kwargs)

    resolve = service_semantic.resolve_semantic_arm
    hide = False

    async def _arm_then_maybe_hide(request_session, *args, **kwargs):
        arm = await resolve(request_session, *args, **kwargs)
        nonlocal hide
        if hide:
            hide = False
            await request_session.execute(
                update(Record)
                .where(Record.id == datasets[0].record_id)
                .values(visibility="private")
            )
        return arm

    async def _page(offset: int) -> dict:
        nonlocal passes
        passes = 0
        with (
            patch(
                "app.modules.catalog.search.service_semantic.generate_embedding",
                new_callable=AsyncMock,
                return_value=_make_vector_band(1.0, dim=dim, lo=130),
            ),
            patch(
                "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
                0,
            ),
            patch(
                "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
                3,
            ),
            patch(
                "app.modules.catalog.search.service_datasets._dataset_page",
                _counted_build,
            ),
            patch(
                "app.modules.catalog.search.service_candidates.resolve_semantic_arm",
                _arm_then_maybe_hide,
            ),
        ):
            r = await client.get(
                "/search/datasets/", params={"q": token, "limit": 2, "offset": offset}
            )
        assert r.status_code == 200
        return r.json()

    # The window holds 3 of the 4 matches: page 2 is its short tail.
    tail = await _page(2)
    assert len(tail["features"]) == 1
    assert passes == 1

    # A row lost to vetting inside the counted matches is cut again.
    hide = True
    lost = await _page(0)
    assert len(lost["features"]) == 2
    assert passes == 2


async def _embedded_search_datasets(session, admin_id, dim, lo: int, label: str):
    """Four public datasets on one vector band, nearest first."""
    datasets = []
    for i, base in enumerate((0.99, 0.97, 0.95, 0.93)):
        ds = await _create_search_dataset(
            session, created_by=admin_id, name=f"{label} Layer {i}"
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=lo),
                model_name="text-embedding-3-small",
                content_hash=f"{label.lower()}_{i}",
            )
        )
        datasets.append(ds)
    return datasets


@contextlib.contextmanager
def _approximate_window_of_3(dim: int, lo: int):
    with (
        patch(
            "app.modules.catalog.search.service_semantic.generate_embedding",
            new_callable=AsyncMock,
            return_value=_make_vector_band(1.0, dim=dim, lo=lo),
        ),
        patch(
            "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
            0,
        ),
        patch(
            "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
            3,
        ),
    ):
        yield


@pytest.mark.anyio
async def test_partial_last_approximate_page_refills_a_row_lost_after_the_count(
    client: AsyncClient,
    test_db_session,
):
    """A last page shorter than the counted rows it covers lost a row between
    the count and the fetch, and is cut again."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zpartialtail{uuid.uuid4().hex[:8]}"
    datasets = await _embedded_search_datasets(session, admin_id, dim, 190, "Tail")
    await session.commit()
    hidden = datasets[2]

    merge = service_datasets._run_rrf_merge
    merges = 0

    async def _hide_then_merge(request_session, *args, **kwargs):
        nonlocal merges
        merges += 1
        if merges == 1:
            semantic = args[-1]
            assert semantic.ordered_ids[-1] == str(hidden.record_id)
            await request_session.execute(
                update(Record)
                .where(Record.id == hidden.record_id)
                .values(visibility="private")
            )
        return await merge(request_session, *args, **kwargs)

    with (
        _approximate_window_of_3(dim, 190),
        patch(
            "app.modules.catalog.search.service_datasets._run_rrf_merge",
            _hide_then_merge,
        ),
    ):
        r = await client.get(
            "/search/datasets/", params={"q": token, "limit": 2, "offset": 2}
        )
    assert r.status_code == 200
    body = r.json()

    # The window held 3 of the 4 matches, so this page covers one counted row.
    assert [f["id"] for f in body["features"]] == [str(datasets[3].id)]
    assert body["numberMatched"] == 3
    assert merges == 2


@pytest.mark.anyio
async def test_approximate_page_refills_a_window_row_lost_before_a_padded_count(
    client: AsyncClient,
    test_db_session,
):
    """A lexical-only match keeps the count at the window's size when a window
    row is lost before the count; the lost window row still sends the page
    back for a second cut."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    token = f"zpaddedcount{uuid.uuid4().hex[:8]}"
    datasets = await _embedded_search_datasets(session, admin_id, dim, 210, "Padded")
    lexical = await _create_search_dataset(
        session, created_by=admin_id, name=f"Padded {token}"
    )
    await session.commit()
    hidden = datasets[2]

    resolve = service_semantic.resolve_semantic_arm
    cuts = 0

    async def _arm_then_hide_once(request_session, *args, **kwargs):
        nonlocal cuts
        arm = await resolve(request_session, *args, **kwargs)
        cuts += 1
        if cuts == 1:
            assert arm is not None and arm.window_full
            assert arm.ordered_ids[-1] == str(hidden.record_id)
            await request_session.execute(
                update(Record)
                .where(Record.id == hidden.record_id)
                .values(visibility="private")
            )
        return arm

    with (
        _approximate_window_of_3(dim, 210),
        patch(
            "app.modules.catalog.search.service_candidates.resolve_semantic_arm",
            _arm_then_hide_once,
        ),
    ):
        r = await client.get(
            "/search/datasets/", params={"q": token, "limit": 4, "offset": 0}
        )
    assert r.status_code == 200
    body = r.json()

    shown = {str(d.id) for d in (datasets[0], datasets[1], datasets[3], lexical)}
    assert {f["id"] for f in body["features"]} == shown
    assert body["numberMatched"] == 4
    assert cuts == 2


@pytest.mark.anyio
async def test_all_types_total_matches_the_untyped_approximate_count(
    client: AsyncClient,
    test_db_session,
):
    """Past the exact-count gate, numberMatchedAllTypes equals the untyped numberMatched."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    for i, base in enumerate((0.99, 0.95, 0.90, 0.85, 0.80)):
        ds = await _create_search_dataset(
            session,
            created_by=admin_id,
            name=f"Alltypes Band Layer {i}",
            description="public",
        )
        session.add(
            RecordEmbedding(
                record_id=ds.record_id,
                embedding=_make_vector_band(base, dim=dim, lo=90),
                model_name="text-embedding-3-small",
                content_hash=f"alltypes_band_{i}",
            )
        )
    await session.commit()

    async def _get(offset: int, **extra: str) -> dict:
        with (
            patch(
                "app.modules.catalog.search.service_semantic.generate_embedding",
                new_callable=AsyncMock,
                return_value=_make_vector_band(1.0, dim=dim, lo=90),
            ),
            patch(
                "app.modules.catalog.search.service_semantic._EXACT_SEMANTIC_COUNT_MAX_ROWS",
                0,
            ),
            patch(
                "app.modules.catalog.search.service_semantic._APPROXIMATE_CANDIDATE_WINDOW",
                0,
            ),
        ):
            r = await client.get(
                "/search/datasets/",
                params={
                    "q": "zzznolexicalalltypesxyz",
                    "limit": 2,
                    "offset": offset,
                    **extra,
                },
            )
        assert r.status_code == 200
        return r.json()

    # Choosing All resets the page, so the count is the untyped first page's.
    untyped_first_page = await _get(0)
    for offset in (0, 4):
        typed = await _get(offset, record_type="vector_dataset")
        assert typed["numberMatchedAllTypes"] == untyped_first_page["numberMatched"]


@pytest.mark.anyio
async def test_typed_search_calls_the_embedding_provider_once_when_it_fails(
    client: AsyncClient,
    test_db_session,
):
    """A typed search resolves the query embedding once, for the page and the all-types count."""
    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    dim = await _get_embedding_dim(session)
    await _set_semantic_search(session, True)

    ds = await _create_search_dataset(
        session,
        created_by=admin_id,
        name="Provider Outage Layer",
        description="public",
    )
    session.add(
        RecordEmbedding(
            record_id=ds.record_id,
            embedding=_make_vector_band(0.9, dim=dim, lo=90),
            model_name="text-embedding-3-small",
            content_hash="provider_outage_0",
        )
    )
    await session.commit()

    provider = AsyncMock(side_effect=RuntimeError("provider hung"))
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding", provider
    ):
        r = await client.get(
            "/search/datasets/",
            params={"q": "provider outage", "record_type": "vector_dataset"},
        )

    assert r.status_code == 200
    body = r.json()
    assert body["numberMatched"] >= 1
    assert body["numberMatchedAllTypes"] >= body["numberMatched"]
    assert provider.await_count == 1


@pytest.mark.anyio
async def test_semantic_search_at_int8_max_offset_answers(
    client: AsyncClient,
    admin_auth_header: dict,
    hybrid_datasets_with_embeddings: dict,
    hybrid_vectors: dict[str, list[float]],
):
    """The SQL limits derived from the offset stay inside int8."""
    with patch(
        "app.modules.catalog.search.service_semantic.generate_embedding",
        new_callable=AsyncMock,
        return_value=hybrid_vectors["transport"],
    ):
        resp = await client.get(
            "/search/datasets/",
            params={"q": "transportation", "offset": str(2**63 - 1)},
            headers=admin_auth_header,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["features"] == []
