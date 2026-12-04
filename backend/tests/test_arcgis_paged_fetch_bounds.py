"""The ArcGIS paged fetch is bounded whatever feature count the server claims."""

from __future__ import annotations

import tracemalloc
from unittest.mock import AsyncMock

import pytest

from app.core.failure_reason import failure_code, redact_failure_reason
from app.processing.ingest import ogr
from app.processing.ingest.tasks_arcgis import run_paged_arcgis_service_fetch

pytestmark = pytest.mark.anyio

_ARGS = dict(
    service_type_raw="ArcGIS FeatureServer",
    service_type="arcgis_featureserver",
    source_url="https://services.arcgis.example/ORG/arcgis/rest/services/x/FeatureServer",
    layer_name="x",
    layer_id=0,
    token=None,
    staging_table="staged_t",
    db_conn_str="PG:dbname=x",
    schema="data",
    order_field="OBJECTID",
)


class _Stop(Exception):
    pass


@pytest.mark.parametrize(
    "paging",
    [(2000, True, "OBJECTID"), (2000, False, None), (None, False, None)],
    ids=["ordered-paging", "no-order-field", "no-layer-info"],
)
async def test_a_count_past_what_the_table_can_hold_is_refused_at_the_probe(
    monkeypatch, paging
) -> None:
    from app.modules.catalog.sources.adapters import arcgis
    from app.processing.ingest.tasks_vector import _fetch_arcgis_import_page_info

    monkeypatch.setattr(
        arcgis, "fetch_arcgis_pagination_info", AsyncMock(return_value=paging)
    )
    monkeypatch.setattr(
        arcgis, "fetch_arcgis_feature_count", AsyncMock(return_value=2**31)
    )

    with pytest.raises(ogr.IngestionError) as exc_info:
        await _fetch_arcgis_import_page_info(_ARGS["source_url"], 0, None)

    reason = redact_failure_reason(exc_info.value)
    assert failure_code(reason) == "arcgis_layer_too_large"
    assert reason == (
        "The ArcGIS layer reports 2147483648 features, more than an import "
        "can hold (2147483647)."
    )


async def test_a_count_a_table_can_hold_passes_the_probe(monkeypatch) -> None:
    from app.modules.catalog.sources.adapters import arcgis
    from app.processing.ingest.tasks_vector import _fetch_arcgis_import_page_info

    monkeypatch.setattr(
        arcgis,
        "fetch_arcgis_pagination_info",
        AsyncMock(return_value=(2000, False, None)),
    )
    monkeypatch.setattr(
        arcgis, "fetch_arcgis_feature_count", AsyncMock(return_value=2**31 - 1)
    )

    assert await _fetch_arcgis_import_page_info(_ARGS["source_url"], 0, None) == (
        2**31 - 1,
        2000,
        False,
        None,
    )


async def test_the_first_page_is_fetched_before_the_offsets_are_listed(
    monkeypatch,
) -> None:
    peaks: list[int] = []

    async def _first_page(*_args, **_kwargs) -> None:
        peaks.append(tracemalloc.get_traced_memory()[1])
        raise _Stop

    monkeypatch.setattr(ogr, "run_ogr2ogr_service", _first_page)

    tracemalloc.start()
    try:
        with pytest.raises(_Stop):
            await run_paged_arcgis_service_fetch(
                **_ARGS, feature_count=1_000_000, page_size=1
            )
    finally:
        tracemalloc.stop()

    # A list of a million offsets alone is tens of megabytes.
    assert peaks[0] < 5 * 1024 * 1024
