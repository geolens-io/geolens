"""Unit test for the ProcessingPort seam.

Constructs a minimal FakeProcessingPort with canned return values and
passes it to a service-layer function in app/processing/ai/service.py
(the function takes `port: ProcessingPort` as keyword-only)
to verify the seam is genuinely testable in isolation without a database
or LLM.

AI features consume catalog data exclusively through the Protocol, which a
focused unit test can verify by swapping in a fake ProcessingPort.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.ai_tool_doubles import read_on_the_given_session


class FakeProcessingPort:
    """Minimal stub implementing the ProcessingPort surface with canned returns.

    All async methods use async def; sync methods use def. All return canned
    values — no real database I/O. Structurally satisfies ProcessingPort
    (PEP 544 structural subtyping).
    """

    def __init__(self):
        _dataset_id = uuid.uuid4()
        self._dataset = MagicMock()
        self._dataset.id = _dataset_id
        self._dataset.table_name = "test_dataset_table"
        self._dataset.geometry_type = "Polygon"
        self._dataset.feature_count = 100
        self._dataset.srid = 4326
        self._dataset.original_srid = 4326
        self._dataset.source_format = "GeoJSON"
        self._dataset.source_filename = "test.geojson"
        self._dataset.source_url = None
        self._dataset.column_info = [{"name": "area", "type": "float"}]
        self._dataset.sample_values = {"area": [1.0, 2.0, 3.0]}
        self._dataset.quality_detail = None
        self._dataset.quality_statement = None
        self._dataset.current_version = 1
        self._dataset.is_3d = False
        self._dataset.record_id = uuid.uuid4()
        self._dataset.attributes = []

        self._dataset.record = MagicMock()
        self._dataset.record.id = uuid.uuid4()
        self._dataset.record.title = "Test Dataset"
        self._dataset.record.summary = "A test dataset for unit tests"
        self._dataset.record.keywords = []
        self._dataset.record.spatial_extent = None
        self._dataset.record.lineage_summary = None
        self._dataset.record.source_organization = None
        self._dataset.record.access_constraints = None
        self._dataset.record.temporal_start = None
        self._dataset.record.temporal_end = None
        self._dataset.record.record_type = "dataset"
        self._dataset.record.created_at = None

        self._map = MagicMock()
        self._map.id = uuid.uuid4()
        self._map.name = "Test Map"
        self._map.created_by = None
        self._map.basemap_style = "default"

        self._dataset_id = str(_dataset_id)

    # -------------------------------------------------------------------------
    # Read-side
    # -------------------------------------------------------------------------

    async def search_datasets(
        self, session, user, user_roles, filters, *, embedding=...
    ):
        return ([self._dataset], 1)

    def apply_visibility_filter(
        self, stmt, user, user_roles, record_cls, grant_cls=None
    ):
        return stmt  # No-op: returns stmt unmodified

    async def check_dataset_access(
        self, session, dataset, dataset_id, user, *, user_roles=None
    ):
        return user_roles or set()

    async def check_dataset_write_access(
        self, session, dataset, dataset_id, user, *, user_roles=None
    ):
        return user_roles or set()

    async def get_user_roles(self, session, user):
        return {"viewer"}

    async def refresh_caller(self, session, user):
        return {"viewer"}

    async def recheck_after_locks(
        self,
        session,
        user,
        *,
        dataset_reads=(),
        references_caller=False,
        unreadable_is_missing=False,
    ):
        return None

    async def vrt_members_beyond_audience(self, session, member_ids, vrt):
        return []

    async def vrts_beyond_member_audience(self, session, vrts):
        return [False] * len(vrts)

    async def run_analysis_preview(
        self,
        session,
        dataset,
        operation,
        *,
        user_id,
        distance_meters=None,
        mask=None,
        # The protocol carries a mask DATASET for clip-by-layer.
        mask_dataset=None,
    ):
        return None

    async def get_dataset(self, session, dataset_id):
        if str(dataset_id) == self._dataset_id:
            return self._dataset
        return None

    async def get_record(self, session, record_id):
        return self._dataset.record

    async def get_column_stats(
        self,
        session,
        table_name,
        column_name,
        *,
        class_count=5,
        allowed_tables=None,
    ):
        return {
            "min": 0.0,
            "max": 100.0,
            "count": 100,
            "mean": 50.0,
            "quantiles": [25.0, 50.0, 75.0],
        }

    async def get_distinct_values(
        self, session, table_name, column_name, limit=100, *, allowed_tables=None
    ):
        return ["A", "B", "C"]

    async def get_column_null_cardinality(
        self,
        session,
        table_name,
        columns,
        *,
        allowed_tables=None,
        max_columns=20,
        sample_size=10000,
    ):
        # Stable stub: one entry per requested column with plausible values.
        return {
            col: {
                "null_count": 0,
                "distinct_count": 10,
                "total_count": 100,
                "approximate": False,
            }
            for col in columns[:max_columns]
        }

    def extract_bbox(self, dataset):
        return [-74.0, 40.7, -73.9, 40.8]

    # -------------------------------------------------------------------------
    # InstrumentedAttribute encapsulators
    # -------------------------------------------------------------------------

    async def get_records_without_embeddings(self, session, *, force=False):
        return [self._dataset.record]

    async def get_datasets_meta_by_ids(self, session, ids):
        return [
            (
                self._dataset.id,
                self._dataset.table_name,
                self._dataset.geometry_type,
            )
        ]

    async def get_catalog_vocabulary(self, session, *, user, user_roles):
        return ["test", "vocabulary", "keyword"]

    async def get_keywords_for_records(self, session, record_ids, *, user, user_roles):
        if not record_ids:
            return []
        return ["related", "keywords"]

    async def get_record_keyword_count(self, session, record_id):
        return 0

    async def get_attribute_metadata(self, session, dataset_id):
        return []

    async def get_dataset_version(self, session, dataset_id):
        return None

    # -------------------------------------------------------------------------
    # Write-side
    # -------------------------------------------------------------------------

    async def create_dataset(
        self,
        session,
        table_name,
        title,
        created_by,
        *,
        summary=None,
        visibility="private",
        ingestion=None,
    ):
        return self._dataset

    async def create_map(self, session, name, description, created_by, notes=None):
        self._map.name = name
        return self._map

    async def update_map(self, session, map_id, **kwargs):
        return (self._map, [], None, None)

    async def update_dataset_metadata(self, session, dataset_id, fields, *, actor_id):
        return None

    def create_ingestion_result(self, **kwargs):
        result = MagicMock()
        for k, v in kwargs.items():
            setattr(result, k, v)
        return result

    async def reconcile_distributions(
        self, session, dataset_id, record_id, table_name, geometry_type=None
    ):
        # Reports "nothing changed", the outcome that leaves the
        # stored distribution set alone — a double that invented rows would
        # make every caller's test depend on this fake's template table.
        return [], []

    # -------------------------------------------------------------------------
    # Source preview helper
    # -------------------------------------------------------------------------

    def build_gdal_source(
        self,
        service_type,
        base_url,
        layer_name,
        layer_id=None,
        token=None,
        order_field=None,
        result_limit=None,
        result_offset=None,
        object_ids=None,
        force_arcgis_geojson=False,
    ):
        return (f"{service_type}:{base_url}", layer_name)

    async def fetch_arcgis_id_plan(
        self,
        base_url,
        layer_id,
        client,
        token=None,
        *,
        expected_oid_field=None,
        current_version=None,
    ):
        return MagicMock()

    # -------------------------------------------------------------------------
    # ORM class helpers (Plans 02 + 03a/03b)
    # -------------------------------------------------------------------------

    def get_record_orm_class(self):
        return MagicMock  # Stand-in — tests don't construct real SQL with it

    def get_grant_orm_class(self):
        return MagicMock

    def get_dataset_orm_class(self):
        return MagicMock

    def get_retired_table_name_orm_class(self):
        return MagicMock

    def get_dataset_version_orm_class(self):
        return MagicMock

    def get_record_distribution_orm_class(self):
        return MagicMock

    def get_attribute_metadata_orm_class(self):
        return MagicMock

    def compute_schema_diff(
        self, old_columns, new_columns, old_feature_count, new_feature_count
    ):
        return {}

    async def resolve_stac_binding(
        self, *, item_href, item_id, collection_id, asset_href, asset_key
    ):
        # The STAC refresh strategy's one crossing of this port.
        # A fake that reached the network would make every test using this
        # double depend on a third-party catalog, so it reports the shape and
        # nothing else — "asked, and nothing was established" — which is the
        # outcome that changes no stored pointer.
        from app.modules.catalog.sources.stac_resolve import StacResolution

        return StacResolution("inaccessible", "network_error")

    # -------------------------------------------------------------------------
    # Dataset-with-attributes loader (Plan 02)
    # -------------------------------------------------------------------------

    async def get_dataset_with_attributes(self, session, dataset_id):
        if str(dataset_id) == self._dataset_id:
            return self._dataset
        return None

    async def resolve_manifest_collection(self, session, ref, user, *, may_create):
        return None, "A033"

    async def add_dataset_to_manifest_collection(
        self, session, collection_id, dataset_id, user
    ):
        return "A033"

    async def plan_manifest_groups(
        self,
        session,
        dataset_id,
        group_ids,
        user,
        *,
        level,
        planned_from=None,
        granted_at_plan=None,
        record_status=None,
    ):
        return None

    async def apply_manifest_groups(
        self,
        session,
        dataset_id,
        group_ids,
        user,
        *,
        audience_before,
        planned_from,
        granted_at_plan,
    ):
        return None, False

    async def manifest_publication_refusal(
        self, session, dataset_id, *, visibility, record_status, group_ids
    ):
        return None

    async def manifest_dataset_group_names(self, session, dataset_id, user):
        return None

    async def apply_manifest_attributes(
        self, session, dataset_id, attributes, *, actor_id
    ):
        return [a["source_name"] for a in attributes]

    async def apply_manifest_maps(
        self,
        session,
        maps,
        user,
        *,
        dry_run,
        dataset_ids_by_key,
        pending_datasets,
        unsettled_dataset_ids,
        public_fallback,
        client,
        ip_address,
    ):
        return []


# =============================================================================
# Tests
# =============================================================================


@pytest.mark.asyncio
async def test_fake_processing_port_satisfies_protocol() -> None:
    """Verify FakeProcessingPort structurally satisfies ProcessingPort.

    Uses isinstance() on the @runtime_checkable Protocol. This proves
    FakeProcessingPort can stand in for DefaultProcessingPort in tests
    (structural check).

    runtime_checkable on a Protocol only verifies attribute PRESENCE, not
    method signatures (PEP 544). The signature spot-checks below catch the
    most common drift forms — a renamed/dropped parameter on a Port method
    that callers actually rely on.
    """
    import inspect

    from app.core.processing_port import ProcessingPort

    port = FakeProcessingPort()
    assert isinstance(port, ProcessingPort), (
        "FakeProcessingPort does not satisfy ProcessingPort Protocol — "
        "a method required by ProcessingPort is missing or has the wrong signature."
    )

    # Signature spot-checks for the most fragile / call-site-sensitive methods.
    # runtime_checkable doesn't verify these; do it explicitly.
    sig = inspect.signature(port.get_distinct_values)
    assert "limit" in sig.parameters, (
        "get_distinct_values lost its limit parameter — call sites in "
        "ai/service.py and chat_service.py rely on it"
    )
    assert "allowed_tables" in sig.parameters, (
        "get_distinct_values lost its allowed_tables kwarg"
    )

    sig = inspect.signature(port.get_dataset_with_attributes)
    assert "dataset_id" in sig.parameters, (
        "get_dataset_with_attributes lost its dataset_id parameter — "
        "metadata_service._build_dataset_context relies on it"
    )

    sig = inspect.signature(port.get_keywords_for_records)
    assert "record_ids" in sig.parameters, (
        "get_keywords_for_records lost its record_ids parameter — "
        "metadata_service._get_related_keywords_from_embeddings relies on it"
    )

    sig = inspect.signature(port.get_column_stats)
    assert "class_count" in sig.parameters, (
        "get_column_stats lost its class_count kwarg"
    )

    # Exercise read methods to confirm canned returns work
    fake_session = AsyncMock()
    datasets, count = await port.search_datasets(
        fake_session, None, {"viewer"}, MagicMock()
    )
    assert count == 1
    assert datasets[0].id == uuid.UUID(port._dataset_id)

    bbox = port.extract_bbox(datasets[0])
    assert bbox == [-74.0, 40.7, -73.9, 40.8]


@pytest.mark.asyncio
async def test_the_shipped_port_implements_the_contract_it_declares() -> None:
    """The default is held to the same Protocol the fake is.

    Without this, ``ProcessingPort`` is only ever checked against a test
    double, and a method added to the contract could be missing from the
    implementation every non-overlay install actually runs.
    """
    from app.core.processing_port import ProcessingPort
    from app.platform.extensions.defaults import DefaultProcessingPort

    assert isinstance(DefaultProcessingPort(), ProcessingPort)


@pytest.mark.asyncio
async def test_a_port_missing_reconcile_distributions_does_not_satisfy_the_contract() -> (
    None
):
    """Why EXTENSION_API_VERSION went 4 -> 5.

    ``reconcile_distributions`` is a REQUIRED method, not an optional one: the
    registered-PostGIS refresh and the reupload swap call it inside their write
    transactions whenever the modality changed. An overlay that replaces the
    ``processing_port`` slot without it would raise AttributeError there, which
    is why the loader has to refuse the overlay at boot instead — and the
    version bump is what makes it refuse.
    """
    from app.core.processing_port import ProcessingPort

    class _OverlayPortWithoutIt:
        """Everything the fake offers, minus the one method under test."""

        def __init__(self) -> None:
            self._inner = FakeProcessingPort()

        def __getattr__(self, name):
            if name == "reconcile_distributions":
                raise AttributeError(name)
            return getattr(self._inner, name)

    assert isinstance(FakeProcessingPort(), ProcessingPort)
    assert not isinstance(_OverlayPortWithoutIt(), ProcessingPort)


@pytest.mark.asyncio
async def test_processing_port_seam_search_tool(monkeypatch) -> None:
    """Verify _execute_search_tool runs through FakeProcessingPort without a database.

    Demonstrates the seam: the AI service function receives `port` via
    keyword-only parameter and invokes port.search_datasets + port.extract_bbox
    entirely without a real database or LLM call.

    This shows AI features consume catalog data exclusively through the
    Protocol: a focused unit test can swap in a fake ProcessingPort.
    """
    from app.processing.ai.service import _execute_search_tool

    read_on_the_given_session(monkeypatch, {"viewer"})
    port = FakeProcessingPort()
    fake_session = AsyncMock()
    fake_user = MagicMock(id=uuid.uuid4(), username="test_user")

    results = await _execute_search_tool(
        fake_session,
        fake_user,
        {"viewer"},
        {"q": "polygon datasets", "limit": 5},
        port=port,
    )

    # FakeProcessingPort.search_datasets returns ([self._dataset], 1)
    assert isinstance(results, list), "Expected a list of dataset dicts"
    assert len(results) == 1, f"Expected 1 result, got {len(results)}"

    result = results[0]
    assert result["id"] == port._dataset_id
    assert result["title"] == "Test Dataset"
    assert result["geometry_type"] == "Polygon"
    # extract_bbox canned return [-74.0, 40.7, -73.9, 40.8]
    assert result["extent_bbox"] == [-74.0, 40.7, -73.9, 40.8]
