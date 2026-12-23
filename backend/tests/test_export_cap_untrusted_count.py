"""The export cap counts live when the recorded feature_count is NULL or a registered table's."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.processing.export import selection
from app.processing.export.schemas import ExportFormat

pytestmark = pytest.mark.anyio


def _dataset(*, feature_count, source_format, origin_ref=None):
    return SimpleNamespace(
        feature_count=feature_count,
        table_name="t_points",
        column_info=[{"name": "pop", "type": "integer"}],
        geometry_type="Point",
        source_format=source_format,
        record=SimpleNamespace(record_type="vector_dataset"),
        origin_ref=origin_ref,
    )


@pytest.fixture
def live_count(monkeypatch):
    monkeypatch.setattr(selection, "_MAX_EXPORT_FEATURES", 5)
    answer = {"rows": 6, "calls": 0}

    async def _count(db, **kwargs):
        answer["calls"] += 1
        return answer["rows"]

    monkeypatch.setattr(selection, "_count_selected_features", _count)
    return answer


async def _check(dataset):
    return await selection.check_selection(
        None, dataset, format=ExportFormat.geojson, bbox=None, where=None, schema="data"
    )


@pytest.mark.parametrize(
    "dataset",
    [
        _dataset(feature_count=None, source_format="geojson"),
        # A registered table counted at 3 that has since grown.
        _dataset(feature_count=3, source_format=None),
        _dataset(feature_count=3, source_format=None, origin_ref={"managed": False}),
    ],
    ids=["null-count", "registered-stale", "registered-unmanaged"],
)
async def test_an_untrusted_count_over_the_cap_is_refused(live_count, dataset):
    with pytest.raises(selection.SelectionTooLargeError, match="unfiltered-export"):
        await _check(dataset)
    assert live_count["calls"] == 1


async def test_an_untrusted_count_under_the_cap_is_allowed(live_count):
    live_count["rows"] = 5
    dataset = _dataset(feature_count=None, source_format=None)
    assert await _check(dataset) == (None, None)
    assert live_count["calls"] == 1


async def test_an_owned_tables_recorded_count_is_trusted(live_count):
    for dataset in (
        _dataset(feature_count=3, source_format="geojson"),
        _dataset(feature_count=3, source_format=None, origin_ref={"managed": True}),
    ):
        assert await _check(dataset) == (None, None)
    assert live_count["calls"] == 0
