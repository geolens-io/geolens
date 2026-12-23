import pytest
from pydantic import BaseModel

from app.modules.catalog.datasets.domain.schemas import (
    DatasetResponse,
    DatasetRetentionResponse,
)
from app.modules.catalog.search.schemas import OGCRecordProperties
from app.standards.ogc.schemas import OGCCollectionMetadata


@pytest.mark.parametrize(
    ("model", "published_slots"),
    [
        (DatasetRetentionResponse, {2: "cutoff"}),
        (DatasetResponse, {30: "original_srid", 66: "metadata_warnings", 69: "groups"}),
        (OGCCollectionMetadata, {4: "extent", 6: "crs"}),
        (OGCRecordProperties, {31: "last_checked_at", 47: "raster:bands"}),
    ],
)
def test_response_fields_keep_their_published_sdk_slots(
    model: type[BaseModel], published_slots: dict[int, str]
) -> None:
    """Python SDK constructors put required fields first, then optional fields in schema order."""
    schema = model.model_json_schema(mode="serialization")
    required = schema["required"]
    order = required + [name for name in schema["properties"] if name not in required]
    assert {slot: order[slot] for slot in published_slots} == published_slots
