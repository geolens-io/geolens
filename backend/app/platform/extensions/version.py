"""Extension API version contract for GeoLens overlay compatibility.

``EXTENSION_API_VERSION`` is an **integer** that increments whenever a Protocol
signature or registry contract changes in a way that requires overlay updates.

Bump convention
---------------
Bump this constant (and update overlay packages before re-releasing core) when:

- A required method is added to or removed from any Protocol in ``protocols.py``.
- A registry key is renamed or its expected type changes.
- The ``register_extensions(registry)`` calling convention changes.
- A single-slot vs. additive-slot classification changes for an existing key.

**Do NOT bump** for new optional methods, new registry keys overlays may
optionally populate, or internal implementation changes with no contract
impact.

Overlay declaration
-------------------
Each overlay **should** declare, as a module-level attribute in its
``register_extensions`` module::

    from app.platform.extensions.version import EXTENSION_API_VERSION

The loader reads it via ``getattr(loader, "EXTENSION_API_VERSION", None)``
and calls ``check_extension_api_version()`` before invoking the overlay. An
overlay that doesn't declare a version is treated as legacy/version-0 and
loads with a WARNING; only a declared-but-mismatched version is a hard
failure.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: v2 adds required ConnectorExtension discovery/dispatch methods and makes
#: the existing ``connectors`` registry key conflict-guarded as a single slot.
#
# 2 -> 3: ProcessingPort.run_analysis_preview gained an optional
# ``mask_dataset`` keyword (chat clips a layer by another layer). Optional
# with a default, so unimplementing overlays are unaffected, but any overlay
# that DOES implement the method must accept the new keyword.
#
# 3 -> 4: PermissionExtension gained a required
# ``record_audience`` method — the audience-shaped reading of the same
# policy ``filter_visible``/``can_access_dataset`` already express. An
# overlay replacing the ``permission`` slot must implement it, and must keep
# it in sync whenever it changes either of those two: core can't tell a
# missing answer from a wrong one, so it takes the conservative refusal.
#
# 4 -> 5: ProcessingPort gained a required
# ``reconcile_distributions`` method, called by the registered-PostGIS
# refresh and the reupload swap whenever dataset modality changes. An
# overlay missing it loads cleanly, then raises AttributeError inside the
# write transaction of the first refresh that matters.
#
# 5 -> 6: CatalogPort gained a required
# ``fetch_raster_meta_bulk_without_vrt`` method (the STAC router reads
# raster meta through the port instead of importing processing ORM). Called
# on every STAC item/item-page response, including empty pages; an overlay
# missing it raises AttributeError on the first STAC request.
#
# 6 -> 7: ProcessingPort gained a required
# ``get_retired_table_name_orm_class`` method — ``generate_table_name``
# lives in processing/ and needs this accessor to probe a catalog model it
# can't import directly. Called on every ingest/analysis-output/layer
# materialization; an overlay missing it raises AttributeError on the first
# upload, and the probe it skips is what stops a freed table name from
# inheriting its predecessor's cached authorization.
#
# 7 -> 8: TWO CatalogPort changes, one bump. A required
# ``resolve_embedding_config`` method — semantic search filters stored
# embeddings on the configuration that produced them, and ``modules/catalog/``
# may not import ``app.processing.*``, so the answer crosses the port.
# Called on every hybrid search; an overlay missing it raises AttributeError
# on the first vector-arm query. And a widened ``generate_embedding``,
# taking a keyword-only ``pinned`` triple (model, dimensions, endpoint) —
# without it, the query vector can come from a different configuration than
# the rows it's ranked against within one request. An overlay on the old
# two-argument signature raises TypeError on the first semantic search.
#
# 8 -> 9: THREE CatalogPort shape changes on the related-items
# path, one bump. ``get_record_embedding`` now returns ``(embedding,
# model_name, config_fingerprint)`` instead of a bare vector, since
# related-items compares two STORED rows and a list of floats can't say
# which model/endpoint produced it; an overlay returning a bare list raises
# when unpacked by ``service_relationships._compute_neighbor_distances``.
# ``get_embedding_distances`` gains required keyword-only ``model_name`` and
# ``config_fingerprint`` — required, not optional, so an overlay can't
# silently keep computing a similarity percentage in the wrong space.
# ``get_nearest_record_ids`` widens to take the caller's already-read anchor
# as a required keyword instead of reading its own, closing a READ COMMITTED
# race where two reads of the same record could anchor ranking and scoring
# on different rows.
#
# These three needed their own bump although 7 -> 8 shipped in the same
# release: the constant pins the contract at a COMMIT, not a release, so an
# overlay declared against the 7 -> 8 commit would boot cleanly and then hit
# AttributeError/TypeError on the first related-items request.
#
# 9 -> 10: CatalogPort gained the required
# ``verified_refresh_service_task`` method. Refresh dispatch must resolve a
# task name that pre-change workers do not register, while ordinary service
# reuploads continue using ``reupload_service_task``.
# 10 -> 11: a single-slot
# "scheduled_refresh_lifecycle" registry key was added. It owns optional
# scheduler/dispatcher tasks while the worker's queue connector is live.
# ProcessingPort.build_gdal_source also gained required object_ids support for
# a verified ArcGIS ID chunk; an older overlay would reject that keyword.
# ProcessingPort.fetch_arcgis_id_plan also crosses the catalog-owned adapter
# through the sanctioned port, avoiding a processing-to-catalog import.
# 11 -> 12: ProcessingPort.build_gdal_source gained the optional
# ``force_arcgis_geojson`` keyword so every chunk in one verified ArcGIS ID
# plan uses the same GDAL driver when any object ID exceeds ESRIJSON's range.
#
# 12 -> 13: CatalogPort gained the required ``cog_may_be_read``
# method. The replacement quota check asks it whether a VRT may still read a
# member's COG before crediting the bytes the publish would keep charged. An
# overlay replacing the ``catalog_port`` slot without it would fail every
# reupload request.
#
# 13 -> 14: ProcessingPort.get_catalog_vocabulary and get_keywords_for_records
# take the caller's ``user`` and ``user_roles`` as required keywords and return
# only keywords of records that caller may read, because AI keyword
# suggestions send both to the model. An overlay on the old signatures fails
# every keyword suggestion request.
#
# 14 -> 15: CatalogPort gained the required ``stored_column_name`` and
# ``get_geometry_types`` methods. The file re-upload preview diffs its columns
# under their stored names and reads the live geometry types to judge review
# reasons, so an overlay replacing the ``catalog_port`` slot without them
# fails every file re-upload preview.
#
# 15 -> 16: CatalogPort gained the required ``restore_previous_version_task``
# method, which the previous-version restore route defers. An overlay
# replacing the ``catalog_port`` slot without it fails every restore request.
#
# 16 -> 17: ProcessingPort gained the required ``vrt_members_beyond_audience``
# method. Raster tile serving and VRT builds ask it whether a mosaic reaches
# anyone who cannot read one of its members, so an overlay replacing the
# ``processing_port`` slot without it fails every VRT tile and build.
#
# 17 -> 18: ProcessingPort gained the required ``vrts_beyond_member_audience``
# method. The tile-token endpoints ask it for every mosaic they mint at once
# and leave out a refused mosaic's bounds, so an overlay replacing the
# ``processing_port`` slot without it fails every raster tile token.
#
# 18 -> 19: a ``restricted`` dataset is now also readable by members of the
# sharing groups granted on it (``dataset_group_grants``). Same signatures, a
# different policy: an overlay replacing the ``permission`` slot must add the
# group branch to ``filter_visible``, ``can_access_dataset`` and
# ``record_audience``, or it denies group members everything core says they
# can read.
#
# 19 -> 20: CacheProvider gained required ``compare_and_set`` and
# ``compare_and_delete`` methods for atomic, token-guarded health-alert claims.
# Cache implementations supplied by overlays must implement both operations.
# 20 -> 21: ProcessingPort.build_gdal_source gained the optional ``return_z``
# keyword so an ArcGIS layer that stores Z is queried with ``returnZ=true``.
# 21 -> 22: BrandingExtension gained the required ``get_reader_theme`` method;
# an overlay's branding extension without it serves pages no reader theme.
# 22 -> 23: CatalogPort gained the required ``queue_ingest_job`` and
# ``refresh_database_task`` methods for database import and refresh.
# 23 -> 24: ProcessingPort gained the required ``resolve_manifest_collection``,
# ``add_dataset_to_manifest_collection``, ``apply_manifest_attributes`` and
# ``apply_manifest_maps`` methods for publish manifest v2.
# 24 -> 25: CatalogPort gained the required ``manifest_v2_reupload_task``, the
# manifest version 2 replacement under a name earlier workers lack.
# 25 -> 26: ``ProcessingPort.apply_manifest_maps`` gained the required
# keyword-only ``dataset_ids_by_key`` and ``pending_dataset_keys``; it is now
# ``apply_manifest_maps(session, maps, user, *, dry_run, dataset_ids_by_key,
# pending_dataset_keys)``.
# 26 -> 27: ``ProcessingPort.apply_manifest_maps`` writes maps outside a dry
# run. Its ``pending_dataset_keys`` became the required ``pending_datasets``
# mapping, and it gained the required keyword-only ``unsettled_dataset_ids``,
# ``public_fallback``, ``client`` and ``ip_address``.
# 27 -> 28: ProcessingPort gained the required ``plan_manifest_groups``,
# ``apply_manifest_groups`` and ``manifest_dataset_group_names`` methods for
# manifest groups.
# 28 -> 29: the values of ``ProcessingPort.apply_manifest_maps``'s
# ``pending_datasets`` mapping became ``PendingManifestDataset``: the
# visibility and record status as before, then the entry's title, the groups
# it shares its dataset with and whether a role grant keeps the dataset
# restricted. A port that unpacks the old two-item tuples fails on them.
# ``RecordAudienceQuery`` gained the optional ``group_ids``, the dataset's
# group grants stated in place of the stored ones, which a publish dry run
# sets for a dataset the request shares. Same signatures: an overlay whose
# ``record_audience`` reads group grants itself, and doesn't delegate that
# to the community default, must answer for the stated groups, or the dry
# run judges the planned share on the stored grants.
# ``ProcessingPort.plan_manifest_groups`` gained the optional keyword-only
# ``planned_from`` and ``granted_at_plan``, with which it answers for a job
# still to publish. A port without them gets a TypeError when an entry with
# groups is sent again while its replacement is queued. It also gained the
# optional keyword-only ``record_status``, and ``ManifestGroupsPlan`` gained
# ``refused``, default None, which a job's plan sets when its write would
# strand one of the owner's shared maps at that ``level`` and status.
# ProcessingPort gained the required ``manifest_publication_refusal``, which
# judges a manifest job's publication by the same guard on the group grants
# its share leaves.
# 29 -> 30: a GET or HEAD request's session is a read-only snapshot. An
# extension that writes on it during one, such as an ``IdentityExtension``
# provisioning a user, must open a session of its own. ProcessingPort gained
# the required ``refresh_caller`` and ``search_datasets`` the optional keyword
# ``embedding``; a port without them fails the AI search and details tools.
# 30 -> 31: ProcessingPort gained the required ``recheck_after_locks``, which
# judges the caller again once a write holds the rows it waits on; a port
# without it fails AI map generation and the VRT source routes. Its keyword
# ``unreadable_is_missing`` answers a withdrawn dataset read with 404; only
# adding a VRT source passes it. A write to a
# map, its layers, share or embed tokens, a group grant or a record's
# visibility, on any session and for no caller, runs inside ``system_write``.
EXTENSION_API_VERSION: int = 31


def check_extension_api_version(name: str, declared_version: int | None) -> None:
    """Raise ``RuntimeError`` if ``declared_version`` is not compatible with core.

    Called by ``load_extensions()`` BEFORE invoking each overlay's
    ``register_extensions`` callback. A version mismatch is a hard error
    that escapes the broad-except in the loader — the operator must fix
    the overlay or pin core to a compatible release before it can boot.

    ``declared_version=None`` (the overlay doesn't declare
    ``EXTENSION_API_VERSION``) is treated as legacy/version-0 and **loads**
    with a WARNING, so overlays released before this constant still boot on
    a core upgrade. Only a concrete, mismatched integer raises.
    """
    if declared_version is None:
        logger.warning(
            "Overlay '%s' does not declare EXTENSION_API_VERSION; treating as "
            "legacy/version-0 and loading. Add `EXTENSION_API_VERSION = %d` to "
            "the overlay's register_extensions module to opt into skew detection. "
            "Core EXTENSION_API_VERSION=%d.",
            name,
            EXTENSION_API_VERSION,
            EXTENSION_API_VERSION,
        )
        return
    if declared_version != EXTENSION_API_VERSION:
        raise RuntimeError(
            f"Overlay '{name}' declares EXTENSION_API_VERSION={declared_version} "
            f"but core requires EXTENSION_API_VERSION={EXTENSION_API_VERSION}. "
            f"Update the overlay to match the core version or pin core to a compatible release."
        )
