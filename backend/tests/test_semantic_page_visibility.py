"""A semantic search page loads its ranked rows through the caller's vetted statement."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import false, select

from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.search.service_candidates import vetting_filters
from app.modules.catalog.search.service_filters import SearchFilters
from app.modules.catalog.search.service_semantic import SemanticArm, _run_rrf_merge
from tests.factories import get_user_id
from tests.test_search import _create_search_dataset

pytestmark = pytest.mark.anyio


async def test_a_ranked_row_no_longer_visible_is_left_off_the_page(
    client, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    marker = f"rrf{uuid.uuid4().hex[:12]}"
    visible = await _create_search_dataset(
        test_db_session, created_by=admin_id, name=f"Visible {marker}"
    )
    hidden = await _create_search_dataset(
        test_db_session,
        created_by=admin_id,
        name=f"Hidden {marker}",
        visibility="private",
    )

    # Both ids were ranked; the private one must not be fetched for anonymous.
    arm = SemanticArm(
        query_vector=[0.0],
        model_name="model",
        config_fingerprint="fingerprint",
        ordered_ids=(str(hidden.record_id), str(visible.record_id)),
        window=10,
        exact=True,
    )
    filters = SearchFilters(q=marker, skip=0, limit=10)
    page_stmt = vetting_filters(
        select(Dataset).join(Record, Dataset.record_id == Record.id),
        None,
        set(),
        filters,
        search_only=True,
    )
    datasets, _total = await _run_rrf_merge(
        test_db_session,
        filters,
        select(Dataset).join(Record).where(false()),
        page_stmt,
        Record.title.label("rank"),
        2,
        arm,
    )

    assert [d.id for d in datasets] == [visible.id]
