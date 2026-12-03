"""AI metadata prompts carry an analysis output's lineage only as the caller may read it."""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.processing.ai import metadata_service
from app.processing.ai.metadata_schemas import (
    KeywordSuggestion,
    KeywordSuggestionsResponse,
    QualityStatementDraftResponse,
    SummaryDraftResponse,
)
from tests.factories import create_dataset, create_user, get_user_id

pytestmark = pytest.mark.anyio

_ENDPOINTS = [
    ("/ai/metadata/summary/", SummaryDraftResponse(draft="A draft.")),
    (
        "/ai/metadata/keywords/",
        KeywordSuggestionsResponse(
            keywords=[KeywordSuggestion(keyword="points", keyword_type="theme")]
        ),
    ),
    ("/ai/metadata/quality-statement/", QualityStatementDraftResponse(draft="Q.")),
]


async def _clipped_output(session) -> tuple[str, str]:
    """A public output clipped by a private mask, and the mask's title."""
    admin_id = await get_user_id(session, "admin")
    secret = f"ZZ Secret Mask {uuid.uuid4().hex[:6]}"
    mask = await create_dataset(
        session, created_by=admin_id, name=secret, visibility="private"
    )
    source = await create_dataset(session, created_by=admin_id, name="Public Points")
    output = await create_dataset(
        session,
        created_by=admin_id,
        name="Clipped points",
        lineage_summary=f"Clipped from 'Public Points' to '{secret}' by admin",
    )
    output.record.derived_from = {
        "dataset_id": str(source.id),
        "operation": "clip",
        "params": {"mask_source": "layer", "mask_dataset_id": str(mask.id)},
    }
    await session.commit()
    return str(output.id), secret


async def _prompt(client: AsyncClient, url: str, response, dataset_id, headers) -> str:
    generate = AsyncMock(return_value=response)
    with (
        patch("app.processing.ai.router._check_ai_available", new=AsyncMock()),
        patch.object(metadata_service, "_generate_structured", new=generate),
    ):
        resp = await client.post(url, json={"dataset_id": dataset_id}, headers=headers)
    assert resp.status_code == 200, resp.text
    return generate.await_args.args[1]


@pytest.mark.parametrize(("url", "response"), _ENDPOINTS)
async def test_prompt_withholds_lineage_naming_a_hidden_input(
    client: AsyncClient, admin_auth_header: dict, test_db_session, url, response
):
    dataset_id, secret = await _clipped_output(test_db_session)
    reader_headers, _ = await create_user(client, admin_auth_header, "editor")
    metadata_service._dataset_context_cache.clear()

    # The admin, who can read the mask, warms the shared context cache first.
    assert secret in await _prompt(client, url, response, dataset_id, admin_auth_header)
    assert secret not in await _prompt(
        client, url, response, dataset_id, reader_headers
    )
