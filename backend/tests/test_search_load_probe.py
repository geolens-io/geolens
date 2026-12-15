"""Exercise the load probe with real responses and a local embedding double."""

import runpy
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.modules.catalog.search import service_semantic
from app.processing.embeddings.models import RecordEmbedding
from tests.factories import create_dataset, get_user_id
from tests.repo_paths import repo_root


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["provider-off", "empty", "timeout", "hybrid"])
async def test_load_probe_reports_only_verified_hybrid_matches(
    client, admin_auth_header, test_db_session, case
):
    root = repo_root(__file__)
    if root == Path("/app"):
        root /= "repo-files"
    task = root / "tests/load/tasks/search.py"
    common = SimpleNamespace(AUTH_HEADERS=admin_auth_header, SEARCH_TERMS=["water"])
    with patch.dict(sys.modules, {"common": common}):
        probe = runpy.run_path(str(task))["search_catalog"]

    session = test_db_session
    marker = await create_dataset(
        session, created_by=await get_user_id(session, "admin"), name="City ponds"
    )
    model = uuid.uuid4().hex
    vector = [0.0] * 1535 + [1.0]
    if case != "empty":
        session.add(
            RecordEmbedding(
                record_id=marker.record_id,
                embedding=vector,
                model_name=model,
                content_hash=uuid.uuid4().hex,
            )
        )
        await session.commit()

    # Other tests can leave embeddings behind. Only this model belongs to the probe.
    async def has_embeddings(db):
        stmt = select(RecordEmbedding.id).where(RecordEmbedding.model_name == model)
        return await db.scalar(stmt) is not None

    provider = AsyncMock(return_value=vector)
    if case == "timeout":
        provider.side_effect = TimeoutError
    port = service_semantic.get_catalog_port()
    with (
        patch.object(
            service_semantic.SEMANTIC_SEARCH_ENABLED,
            "get",
            AsyncMock(return_value=True),
        ),
        patch.object(service_semantic, "get_catalog_port", return_value=port),
        patch.object(port, "has_embeddings", has_embeddings),
        patch.object(
            port,
            "resolve_embedding_config",
            AsyncMock(
                return_value=None
                if case == "provider-off"
                else (model, 1536, None, "active")
            ),
        ),
        patch.object(service_semantic, "generate_embedding", provider),
    ):
        response = await client.get(
            "/search/datasets/",
            params={"q": "zzznolexicalmatchxyz", "limit": 20},
            headers=admin_auth_header,
        )
    assert response.status_code == 200
    assert provider.await_count == int(case in {"timeout", "hybrid"})

    load_client = MagicMock()
    result = load_client.get.return_value.__enter__.return_value
    result.request_meta = {}
    result.status_code = response.status_code
    result.json.return_value = response.json()
    probe(load_client, case, str(marker.id))
    assert load_client.get.call_args.args == ("/api/search/datasets/",)
    assert load_client.get.call_args.kwargs["params"]["q"] == "zzznolexicalmatchxyz"
    result.success.assert_called_once()
    assert result.request_meta["name"] == f"/api/search/datasets/ [{case}]"

    if case != "hybrid":
        probe(load_client, "hybrid", str(marker.id))
        result.failure.assert_called_once()
        assert "hybrid" not in result.request_meta["name"]
