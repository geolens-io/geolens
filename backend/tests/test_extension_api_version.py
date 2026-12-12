"""Tests for EXTENSION_API_VERSION constant + overlay compat check.

Covers:
- An overlay declaring the matching version loads successfully.
- An overlay declaring an incompatible version raises RuntimeError (NOT swallowed to warning).
- An overlay that does not declare a version (treated as version-0/legacy) LOADS with a WARNING
  (backward compatibility — see check_extension_api_version; only declared-mismatch hard-fails).
- A non-version loader exception (e.g. ImportError) is still caught + logged (broad-except preserved).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("_clean_registry")


class TestExtensionApiVersionConstant:
    """EXTENSION_API_VERSION constant exists and is a positive integer."""

    def test_version_is_integer(self):
        """EXTENSION_API_VERSION is an int (not str, not float)."""
        from app.platform.extensions.version import EXTENSION_API_VERSION

        assert isinstance(EXTENSION_API_VERSION, int), (
            f"EXTENSION_API_VERSION must be int, got {type(EXTENSION_API_VERSION)}"
        )

    def test_version_matches_required_overlay_contract(self):
        """The constant is pinned so a bump has to be a deliberate act.

        v2 covered the required connector discovery/dispatch methods. v3 adds
        the ``mask_dataset`` keyword to ``ProcessingPort.run_analysis_preview``
        (chat clip-by-layer) — the ``processing_port`` registry key
        is overlay-populated, so changing that method's signature changes the
        expected type of a registry key, which version.py's bump convention
        names explicitly. v4 adds the required ``record_audience`` method to
        ``PermissionExtension``, which the convention names
        outright: a required method added to a Protocol. v5 adds the required
        ``reconcile_distributions`` method to ``ProcessingPort``,
        the same case again: the registered-PostGIS refresh and the reupload
        swap call it inside their write transactions whenever the modality
        they measured differs from the stored one, so an overlay that replaces
        the ``processing_port`` key without it raises AttributeError mid-write
        instead of being refused at boot. v6 adds the required
        ``fetch_raster_meta_bulk_without_vrt`` method to ``CatalogPort``
        (refactor(stac)), the same case on the sibling port: the STAC router
        reads raster metadata through it on every item and item-page response,
        including an empty page, so an overlay that replaces the
        ``catalog_port`` key without it answers AttributeError instead of a
        page. Being additive is not an exemption — the convention's
        "new optional methods" carve-out means methods with a default no-op,
        and a Protocol method a structural implementer must supply is
        required.

        v7 adds the required ``get_retired_table_name_orm_class`` method to
        ``ProcessingPort``, the same case a third time.
        ``generate_table_name`` lives in processing/ and cannot import the
        catalog model it now probes, so it reaches one through this accessor —
        on every ingest, analysis output, and layer materialization. An overlay
        that replaces the ``processing_port`` key without it raises
        AttributeError on the first upload, and the probe it skips is the one
        keeping a freed table name from reaching a successor that would inherit
        its predecessor's cached authorization.

        v8 carries TWO ``CatalogPort`` changes. A required
        ``resolve_embedding_config`` method: stored embeddings now record the
        configuration that produced them, semantic search filters on it, and
        ``modules/catalog/`` may not import ``app.processing.*``, so the answer
        crosses the port on every hybrid search. And a widened
        ``generate_embedding``, which takes a keyword-only ``pinned`` triple so
        the query vector is produced under the very configuration its ranking
        filters on; an overlay still implementing the two-argument signature
        raises TypeError on the first semantic search. Both are required in the
        convention's sense, and both land in one change, so they share a bump.

        v9 carries two ``CatalogPort`` shape changes, on the
        related-items path. ``get_record_embedding`` returns the anchor row's
        ``(embedding, model_name, config_fingerprint)`` rather than a bare
        vector, because that comparison is between two STORED rows and the
        caller has to be able to name the space it is working in; an overlay
        still returning a list is unpacked into three names by
        ``_compute_neighbor_distances`` and raises on the first related-items
        request. ``get_embedding_distances`` gains required
        keyword-only ``model_name`` and ``config_fingerprint``, required rather
        than defaulted so an overlay cannot keep scoring neighbours in a foreign
        space by omission; the old signature raises TypeError on the same
        request. ``get_nearest_record_ids`` likewise takes the caller's
        already-read anchor as a required keyword rather than reading one for
        itself, so the ranking and the scoring cannot end up on two different
        rows of the same record when a commit lands between two reads.

        Those three were briefly folded into v8 and then un-folded, on the
        reasoning that #1546 and #1580 ship in one release. The constant pins
        the contract at a COMMIT: main was a v8 contract from the moment #1546
        merged, so an overlay declaring 8 against it would have booted cleanly
        against post-#1580 core and then failed on the first related-items
        request, inside a broad handler, as an empty list. Silent skew is what
        this check refuses, and release boundaries are not what it measures.

        v13 adds the required ``cog_may_be_read`` method to ``CatalogPort``.
        The replacement quota check asks it on every reupload request, so an
        overlay that replaces the ``catalog_port`` key without it answers
        AttributeError instead of admitting or refusing the upload.

        v14 widens two ``ProcessingPort`` reads behind AI keyword suggestions.
        ``get_catalog_vocabulary`` and ``get_keywords_for_records`` take the
        caller's ``user`` and ``user_roles`` as required keywords, so the
        vocabulary and similar-dataset keywords sent to the model come only from
        records the caller may read. An overlay still implementing the old
        signatures raises TypeError on every keyword suggestion request.

        v15 adds the required ``stored_column_name`` and ``get_geometry_types``
        methods to ``CatalogPort``. The file re-upload preview calls both, so
        an overlay that replaces the ``catalog_port`` key without them answers
        AttributeError on every file re-upload preview.

        v16 adds the required ``restore_previous_version_task`` method to
        ``CatalogPort``, which the previous-version restore route defers.

        v17 adds the required ``vrt_members_beyond_audience`` method to
        ``ProcessingPort``. Raster tile serving and VRT builds call it, so an
        overlay that replaces the ``processing_port`` key without it fails
        every VRT tile and build.

        v18 adds the required ``vrts_beyond_member_audience`` method to
        ``ProcessingPort``. Both tile-token endpoints call it, so an overlay
        that replaces the ``processing_port`` key without it fails every
        raster tile token.

        v19 lets members of a sharing group granted on a ``restricted``
        dataset read it. The ``permission`` methods keep their signatures, so
        an overlay replacing that key must add the group branch itself.

        v20 adds the required ``compare_and_set`` and ``compare_and_delete``
        methods to ``CacheProvider``. An overlay that replaces the cache
        provider without them fails on its first token-conditional health-alert
        claim.

        v21 makes ``ProcessingPort.build_gdal_source`` take the optional
        ``return_z`` keyword. An overlay that replaces the ``processing_port``
        key without it gets a TypeError on ArcGIS imports.

        v22 adds the required ``get_reader_theme`` method to
        ``BrandingExtension``. An overlay that replaces the ``branding`` key
        without it serves story and dashboard pages no reader theme.

        v23 adds the required ``queue_ingest_job`` and ``refresh_database_task``
        methods to ``CatalogPort``. An overlay that replaces the ``catalog_port``
        key without them fails every database import and refresh.

        v24 adds the required ``resolve_manifest_collection``,
        ``add_dataset_to_manifest_collection``, ``apply_manifest_attributes``
        and ``apply_manifest_maps`` methods to ``ProcessingPort``. An overlay
        that replaces the ``processing_port`` key without them fails manifest
        v2 applies.

        v25 adds the required ``manifest_v2_reupload_task`` method to
        ``CatalogPort``. An overlay that replaces the ``catalog_port`` key
        without it fails every manifest version 2 replacement.

        v26 adds the required keyword-only ``dataset_ids_by_key`` and
        ``pending_dataset_keys`` to ``ProcessingPort.apply_manifest_maps``.

        v27 makes ``ProcessingPort.apply_manifest_maps`` write maps outside a
        dry run, replaces ``pending_dataset_keys`` with the required
        ``pending_datasets`` mapping, and adds the required keyword-only
        ``unsettled_dataset_ids``, ``public_fallback``, ``client`` and
        ``ip_address``. An overlay that
        replaces the ``processing_port`` key with the old signature gets a
        TypeError on every manifest with maps.

        v28 adds the required ``plan_manifest_groups``,
        ``apply_manifest_groups`` and ``manifest_dataset_group_names``
        methods to ``ProcessingPort``. An overlay that replaces the
        ``processing_port`` key without them fails every manifest version 2
        entry that names groups, and every version 2 response.

        v29 makes each value of ``ProcessingPort.apply_manifest_maps``'s
        ``pending_datasets`` a ``PendingManifestDataset``, which adds the
        entry's title, groups and role grant to the visibility and status.
        An overlay port that unpacks the old two-item tuples fails on every
        dry run whose maps name a dataset the request publishes. It also
        adds the optional ``group_ids`` to ``RecordAudienceQuery``: an
        overlay ``record_audience`` that reads group grants itself must
        answer for the stated groups. ``plan_manifest_groups`` takes the
        optional ``planned_from``, ``granted_at_plan`` and ``record_status``,
        and ``ProcessingPort`` gains the required
        ``manifest_publication_refusal``.

        v30 makes a GET or HEAD request's session a read-only snapshot, so an
        extension that writes on it during one fails. ProcessingPort gains the
        required ``refresh_caller`` and the optional ``embedding`` keyword on
        ``search_datasets``.

        v31 adds the required ``recheck_after_locks`` method to
        ``ProcessingPort``. An overlay that replaces the ``processing_port``
        key without it fails every generated map and every VRT source change.

        Update this pin, and the note above it, whenever the constant moves.
        """
        from app.platform.extensions.version import EXTENSION_API_VERSION

        assert EXTENSION_API_VERSION == 31


class TestCheckExtensionApiVersion:
    """check_extension_api_version() helper raises exactly when expected."""

    def test_matching_version_passes(self):
        """check_extension_api_version raises nothing when declared == core version."""
        from app.platform.extensions.version import (
            EXTENSION_API_VERSION,
            check_extension_api_version,
        )

        # Should not raise
        check_extension_api_version("my_overlay", EXTENSION_API_VERSION)

    def test_wrong_version_raises_runtime_error(self):
        """Declared version != core version → RuntimeError naming overlay + both versions."""
        from app.platform.extensions.version import (
            EXTENSION_API_VERSION,
            check_extension_api_version,
        )

        wrong_version = EXTENSION_API_VERSION + 99

        with pytest.raises(RuntimeError) as exc_info:
            check_extension_api_version("acme_overlay", wrong_version)

        msg = str(exc_info.value)
        assert "acme_overlay" in msg, f"Error message must name the overlay; got: {msg}"
        assert str(wrong_version) in msg or str(EXTENSION_API_VERSION) in msg, (
            f"Error message must contain version numbers; got: {msg}"
        )

    def test_none_version_allowed_as_legacy(self):
        """Declared version=None (legacy overlay) is ALLOWED with a WARNING — NOT raised.

        Backward compatibility: the already-released enterprise overlay predates
        EXTENSION_API_VERSION; hard-failing undeclared would brick it on a core
        upgrade. Skew protection only fires on a declared-but-mismatched version.

        Patches the module logger directly (not caplog) so the assertion is immune
        to cross-test global logging state.
        """
        from app.platform.extensions import version as version_mod
        from app.platform.extensions.version import check_extension_api_version

        with patch.object(version_mod, "logger") as mock_logger:
            # Must NOT raise
            check_extension_api_version("legacy_overlay", None)

        assert mock_logger.warning.called, (
            "Undeclared overlay must log a WARNING (legacy/version-0 tolerance)"
        )
        warn_args = mock_logger.warning.call_args
        assert "legacy_overlay" in warn_args.args, (
            f"WARNING must name the overlay; got args: {warn_args.args}"
        )

    def test_error_message_contains_both_versions(self):
        """Version-mismatch error message names both the declared and core versions."""
        from app.platform.extensions.version import (
            EXTENSION_API_VERSION,
            check_extension_api_version,
        )

        declared = (
            EXTENSION_API_VERSION - 1
            if EXTENSION_API_VERSION > 1
            else EXTENSION_API_VERSION + 1
        )

        with pytest.raises(RuntimeError) as exc_info:
            check_extension_api_version("old_overlay", declared)

        msg = str(exc_info.value)
        assert str(declared) in msg, f"Declared version {declared} missing from: {msg}"
        assert str(EXTENSION_API_VERSION) in msg, (
            f"Core version {EXTENSION_API_VERSION} missing from: {msg}"
        )


class TestLoadExtensionsVersionEnforcement:
    """load_extensions() enforces EXTENSION_API_VERSION — version mismatches escape."""

    def _make_versioned_ep(self, name: str, declared_version: int | None):
        """Create a mock entry point whose loader module has EXTENSION_API_VERSION."""
        ep = MagicMock()
        ep.name = name

        # Build a mock loader module with the declared version attribute
        loader_module = MagicMock()
        if declared_version is not None:
            loader_module.EXTENSION_API_VERSION = declared_version
        else:
            # No attribute at all — simulates a legacy overlay
            del loader_module.EXTENSION_API_VERSION

        def _loader(registry: dict):
            registry[name] = "loaded"

        loader_module.register_extensions = _loader

        # ep.load() returns the callable directly; the module is accessed via
        # importlib so we store the version on the loader callable itself
        loader_func = MagicMock(
            side_effect=lambda registry: registry.update({name: "loaded"})
        )
        loader_func.EXTENSION_API_VERSION = (
            declared_version
            if declared_version is not None
            else MagicMock(side_effect=AttributeError)
        )

        ep.load.return_value = loader_func
        # Attach module to allow getattr(loader_func, "EXTENSION_API_VERSION", None)
        if declared_version is not None:
            loader_func.EXTENSION_API_VERSION = declared_version
        else:
            # Remove attribute so getattr returns None
            if hasattr(loader_func, "EXTENSION_API_VERSION"):
                del loader_func.EXTENSION_API_VERSION

        return ep

    def test_matching_version_overlay_loads_ok(self):
        """An overlay declaring the core EXTENSION_API_VERSION loads without error."""
        from app.platform.extensions import _extensions, load_extensions
        from app.platform.extensions.version import EXTENSION_API_VERSION

        ep = MagicMock()
        ep.name = "versioned_ext"

        def _loader(registry: dict):
            registry["versioned_ext"] = "ok"

        loader = MagicMock(side_effect=_loader)
        loader.EXTENSION_API_VERSION = EXTENSION_API_VERSION
        ep.load.return_value = loader

        with patch("app.platform.extensions.entry_points", return_value=[ep]):
            load_extensions()  # Must not raise

        assert "versioned_ext" in _extensions

    def test_wrong_version_overlay_raises(self):
        """An overlay declaring wrong EXTENSION_API_VERSION → RuntimeError (not swallowed)."""
        from app.platform.extensions import load_extensions
        from app.platform.extensions.version import EXTENSION_API_VERSION

        ep = MagicMock()
        ep.name = "bad_version_ext"

        def _loader(registry: dict):
            registry["bad_version_ext"] = "should_not_load"

        loader = MagicMock(side_effect=_loader)
        loader.EXTENSION_API_VERSION = EXTENSION_API_VERSION + 99
        ep.load.return_value = loader

        with patch("app.platform.extensions.entry_points", return_value=[ep]):
            with pytest.raises(RuntimeError, match="bad_version_ext"):
                load_extensions()

    def test_no_version_overlay_loads_as_legacy(self):
        """An overlay without EXTENSION_API_VERSION attr LOADS (legacy/version-0), not raised."""
        from app.platform.extensions import load_extensions

        ep = MagicMock()
        ep.name = "legacy_ext"

        def _loader(registry: dict):
            registry["legacy_ext"] = "loaded_as_legacy"

        # Spec-less mock with no EXTENSION_API_VERSION attr → getattr returns None
        loader_clean = MagicMock(spec=[])
        loader_clean.side_effect = _loader
        ep.load.return_value = loader_clean

        with patch("app.platform.extensions.entry_points", return_value=[ep]):
            # Must NOT raise — legacy overlay loads
            load_extensions()

    def test_non_version_import_error_is_logged_not_raised(self, caplog):
        """Non-version loader exception (ImportError at ep.load()) is still caught + logged.

        This preserves the existing broad-except behavior for non-version errors.
        Only version-mismatch RuntimeErrors escape.
        """
        import logging

        from app.platform.extensions import load_extensions

        ep = MagicMock()
        ep.name = "broken_import_ext"
        ep.load.side_effect = ImportError("missing dependency")

        with patch("app.platform.extensions.entry_points", return_value=[ep]):
            with caplog.at_level(logging.WARNING, logger="app.platform.extensions"):
                load_extensions()  # Must NOT raise; ImportError is swallowed+logged

        # Registry stays empty (not loaded), but no exception propagated
        from app.platform.extensions import _extensions

        assert "broken_import_ext" not in _extensions

    def test_invalid_extension_load_priority_fails_loudly(self):
        from app.platform.extensions import load_extensions
        from app.platform.extensions.version import EXTENSION_API_VERSION

        ep = MagicMock()
        ep.name = "invalid_priority_ext"
        loader = MagicMock()
        loader.EXTENSION_API_VERSION = EXTENSION_API_VERSION
        loader.EXTENSION_LOAD_PRIORITY = "last"
        ep.load.return_value = loader

        with patch("app.platform.extensions.entry_points", return_value=[ep]):
            with pytest.raises(RuntimeError, match="EXTENSION_LOAD_PRIORITY"):
                load_extensions()

    def test_extension_priority_beats_discovery_order(self):
        from app.platform.extensions import load_extensions
        from app.platform.extensions.version import EXTENSION_API_VERSION

        calls: list[str] = []

        def foundation(_registry: dict) -> None:
            calls.append("foundation")

        foundation.EXTENSION_API_VERSION = EXTENSION_API_VERSION  # type: ignore[attr-defined]
        foundation.EXTENSION_LOAD_PRIORITY = 10  # type: ignore[attr-defined]

        def wrapper(_registry: dict) -> None:
            calls.append("wrapper")

        wrapper.EXTENSION_API_VERSION = EXTENSION_API_VERSION  # type: ignore[attr-defined]
        wrapper.EXTENSION_LOAD_PRIORITY = 20  # type: ignore[attr-defined]

        wrapper_ep = MagicMock()
        wrapper_ep.name = "wrapper"
        wrapper_ep.load.return_value = wrapper
        foundation_ep = MagicMock()
        foundation_ep.name = "foundation"
        foundation_ep.load.return_value = foundation

        with patch(
            "app.platform.extensions.entry_points",
            return_value=[wrapper_ep, foundation_ep],
        ):
            load_extensions()

        assert calls == ["foundation", "wrapper"]
