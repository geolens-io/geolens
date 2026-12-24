"""Every column of the catalog schema, sorted into carried, rebuilt and omitted.

A new column fails the first test until someone decides where it goes, and a
carried text column has to reach the package.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app.modules.catalog.maps.models import Map, MapLayer
from app.modules.catalog.stories.models import Story, StoryAsset
from app.platform.storage.provider import get_storage
from tests.factories import create_user
from tests.test_workspace_export_job import (
    every_byte,
    made_here,
    queue,
    read_package,
    run,
    state,
    vector_dataset,
)

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export")]

# carried: its value, or what it names, is in the package. rebuilt: the
# importer makes it again. omitted: it stays on this server.
COLUMNS: dict[str, dict[str, str]] = {
    "ai_token_usage": {
        "omitted": "id user_id subsystem model input_tokens output_tokens created_at",
    },
    "alembic_version": {
        "omitted": "version_num",
    },
    "api_keys": {
        "omitted": (
            "id user_id key_hash fingerprint name is_active expires_at key_epoch "
            "scope dataset_id created_at last_used_at"
        ),
    },
    "app_settings": {
        "carried": "value",
        "omitted": "key",
    },
    "arcgis_signin_attempts": {
        "omitted": "id account_key user_scope attempted_at",
    },
    "attribute_metadata": {
        "carried": (
            "field_name title description units domain_type semantic_role "
            "example_values value_labels user_modified_fields"
        ),
        "rebuilt": "id dataset_id data_type ordinal_position is_nullable is_current",
    },
    "audit_logs": {
        "omitted": (
            "id user_id tenant_id action resource_type resource_id details "
            "ip_address created_at"
        ),
    },
    "cache_generations": {
        "omitted": "name generation",
    },
    "collection_datasets": {
        "carried": "collection_id dataset_id sort_order",
        "omitted": "added_at added_by",
    },
    "collections": {
        "carried": "id name description created_by created_at updated_at",
        "omitted": "tenant_id",
    },
    "dataset_assets": {
        "carried": "key href",
        "rebuilt": "id dataset_id media_type title description roles size_bytes created_at",
    },
    "dataset_grants": {
        "carried": "dataset_id role_id",
    },
    "dataset_group_grants": {
        "carried": "dataset_id group_id",
        "omitted": "granted_by tenant_id created_at",
    },
    "dataset_refresh_runs": {
        "omitted": (
            "id dataset_id tenant_id dataset_version_id ingest_job_id origin_kind "
            "trigger scheduled_for occurrence_key claim_deadline execution_key "
            "source_binding_fingerprint local_edit_baseline data_revision_baseline "
            "verification_policy credential_reference credential_version status "
            "triggered_by started_at claimed_at finished_at feature_count_before "
            "feature_count_after schema_diff verification error_code error_message "
            "created_at"
        ),
    },
    "dataset_relationships": {
        "carried": (
            "id source_dataset_id target_dataset_id source_column target_column "
            "relationship_type label"
        ),
        "rebuilt": "created_at",
    },
    "dataset_storage_cleanup": {
        "omitted": "dataset_id tenant_id record_type estimated_bytes created_at retry_at",
    },
    "dataset_versions": {
        "omitted": (
            "id dataset_id version_number source_filename source_format "
            "feature_count srid geometry_type file_hash column_info "
            "geometry_columns original_srid is_3d n_dims restored_from_version "
            "uploaded_by uploaded_at kept_table kept_at kept_bytes "
            "kept_refreshed_at"
        ),
    },
    "datasets": {
        "carried": (
            "id record_id srid geometry_type quality_statement source_format "
            "source_filename original_srid source_url origin_ref tile_cache_ttl "
            "tile_columns retention_column retention_days"
        ),
        "rebuilt": (
            "table_name feature_count column_info sample_values quality_detail "
            "is_3d n_dims z_min z_max tileset_version tileset_geometric_error "
            "tileset_bounding_volume tileset_content_types "
            "tileset_extensions_required pointcloud_point_count "
            "pointcloud_point_format pointcloud_vertical_crs pointcloud_attempt_id "
            "quicklook_256_uri origin_uri current_version data_revision"
        ),
        "omitted": (
            "last_refreshed_at last_checked_at source_health source_health_detail "
            "schema_drift_status feature_id_issue tenant_id scheduled_refresh_hold "
            "tile_cache_version publication_version retention_confirmation_id "
            "retention_table_oid retention_column_attnum retention_column_type "
            "paused_retention retention_settle_pending"
        ),
    },
    "detached_relations": {
        "omitted": (
            "id table_name tenant_id dataset_id relation_oid previous_owner_id "
            "detached_at"
        ),
    },
    "email_verification_tokens": {
        "omitted": "id user_id token_hash expires_at consumed_at created_at",
    },
    "embed_tokens": {
        "omitted": (
            "id map_id token_hash token_hint name scoped_dataset_ids expires_at "
            "is_active created_by tenant_id created_at allowed_origins use_count "
            "last_used_at updated_at"
        ),
    },
    "feature_create_keys": {
        "omitted": "id dataset_id user_id key gid table_oid attempt row_xmin created_at",
    },
    "group_members": {
        "carried": "group_id user_id",
        "omitted": "tenant_id added_at",
    },
    "groups": {
        "carried": "id name",
        "omitted": "tenant_id created_at updated_at",
    },
    "ingest_jobs": {
        "carried": "user_metadata",
        "omitted": (
            "id dataset_id tenant_id status source_filename file_path source_url "
            "source_layer error_message error_code started_at heartbeat_at "
            "attempt_id completed_at progress current_step rows_processed "
            "created_by created_at"
        ),
    },
    "login_attempts": {
        "omitted": "id account_key device_key failed tripped attempted_at",
    },
    "login_trust_tokens": {
        "omitted": "id token_hash account_key user_id binding expires_at",
    },
    "map_edit_history_events": {
        "omitted": (
            "id map_id actor_id actor_username target_type target_id target_name "
            "action summary details created_at"
        ),
    },
    "map_group_grants": {
        "carried": "map_id group_id",
        "omitted": "granted_by tenant_id created_at",
    },
    "map_icon_assets": {
        "carried": "id name slug media_type storage_key",
        "rebuilt": "size_bytes created_at",
        "omitted": "created_by",
    },
    "map_layer_reads": {
        "omitted": "map_id editor_id map_version layer_ids saw_dem partial",
    },
    "map_layers": {
        "carried": (
            "id map_id dataset_id sort_order visible opacity paint layout "
            "layer_type display_name filter label_config popup_config style_config "
            "show_in_legend manifest_key"
        ),
        "rebuilt": "created_at",
    },
    "map_share_tokens": {
        "omitted": (
            "id map_id token_hash token_hint created_by expires_at is_active created_at"
        ),
    },
    "maps": {
        "carried": (
            "id name description notes center_lng center_lat zoom bearing pitch "
            "basemap_style show_basemap_labels basemap_config plugins legend_title "
            "terrain_config dashboard_config bookmarks show_attribute_table "
            "visibility forked_from manifest_key created_by created_at updated_at"
        ),
        "rebuilt": "thumbnail_uri thumbnail_updated_at og_image_uri",
        "omitted": "removed_layer_ids created_by_api_key_id tenant_id",
    },
    "oauth_accounts": {
        "omitted": "id provider_id user_id tenant_id subject created_at",
    },
    "oauth_providers": {
        "omitted": (
            "id slug display_name provider_type client_id client_secret_encrypted "
            "discovery_url authorize_url token_url userinfo_url idp_entity_id "
            "idp_sso_url idp_certificate sp_entity_id scopes default_role "
            "group_claim group_role_mapping enabled created_at updated_at"
        ),
    },
    "org_memberships": {
        "omitted": "user_id organization_id role created_at",
    },
    "organizations": {
        "omitted": "id name created_at updated_at",
    },
    "procrastinate_events": {
        "omitted": "id job_id type at",
    },
    "procrastinate_jobs": {
        "omitted": (
            "id queue_name task_name priority lock queueing_lock args status "
            "scheduled_at attempts abort_requested worker_id lock_mode"
        ),
    },
    "procrastinate_periodic_defers": {
        "omitted": "id task_name defer_timestamp job_id periodic_id",
    },
    "procrastinate_workers": {
        "omitted": "id last_heartbeat",
    },
    "raster_assets": {
        "carried": (
            "asset_uri sha256 source_sha256 is_dem epsg band_count dtype nodata "
            "width height band_info vrt_type resolution_strategy built_from"
        ),
        "rebuilt": (
            "id dataset_id size_bytes driver storage_backend created_at ingested_at "
            "cog_status quicklook_256_uri quicklook_512_uri is_rotated crs_wkt "
            "crs_is_geographic crs_has_degree_unit crs_metres_per_unit "
            "crs_facts_digest res_x res_y compression status current_generation_id "
            "last_regenerated_at"
        ),
    },
    "record_contacts": {
        "carried": "role name email organization phone extra_json sort_order",
        "rebuilt": "id record_id",
    },
    "record_distributions": {
        "carried": (
            "distribution_type format url title description protocol media_type "
            "is_primary"
        ),
        "rebuilt": "id record_id auto_generated",
    },
    "record_embeddings": {
        "omitted": (
            "id record_id embedding model_name config_fingerprint content_hash "
            "created_at updated_at"
        ),
    },
    "record_keywords": {
        "carried": "keyword vocabulary_uri keyword_type",
        "rebuilt": "id record_id",
    },
    "record_translations": {
        "carried": "language title summary",
        "rebuilt": "id record_id",
    },
    "records": {
        "carried": (
            "id title summary license attribution source_organization owner_org "
            "visibility record_status record_type language temporal_start "
            "temporal_end lineage_summary update_frequency usage_constraints "
            "access_constraints sensitivity_classification theme_category "
            "derived_from created_by updated_by published_at created_at updated_at"
        ),
        "rebuilt": "spatial_extent search_vector",
        "omitted": "tenant_id",
    },
    "refresh_tokens": {
        "omitted": (
            "id user_id family_id rotated_at token_hash expires_at created_at revoked"
        ),
    },
    "retired_table_names": {
        "omitted": (
            "id table_name tenant_id dataset_id relation_oid previous_owner_id "
            "retired_at"
        ),
    },
    "roles": {
        "carried": "name",
        "rebuilt": "id",
        "omitted": "description",
    },
    "saved_searches": {
        "omitted": "id user_id name params created_at updated_at",
    },
    "security_revocation_generation": {
        "omitted": "id generation",
    },
    "stories": {
        "carried": (
            "id title summary visibility draft published published_at "
            "cover_asset_id created_by created_at updated_at"
        ),
        "rebuilt": "draft_revision",
        "omitted": "tenant_id",
    },
    "story_assets": {
        "carried": "id story_id storage_key width height",
        "rebuilt": "byte_size created_at last_used_at",
        "omitted": "created_by tenant_id",
    },
    "story_group_grants": {
        "carried": "story_id group_id",
        "omitted": "granted_by tenant_id created_at",
    },
    "story_maps": {
        "rebuilt": "story_id map_id",
        "omitted": "tenant_id",
    },
    "tenants": {
        "omitted": "id slug organization_id name created_at updated_at shard_id",
    },
    "user_roles": {
        "omitted": "user_id role_id",
    },
    "users": {
        "carried": "id username email",
        "omitted": (
            "tenant_id password_hash status is_active email_verified token_version "
            "key_epoch sessions_revoked_at auth_provider must_change_password "
            "last_login_at created_at updated_at"
        ),
    },
    "vrt_generations": {
        "omitted": (
            "id vrt_dataset_id status started_at heartbeat_at completed_at "
            "duration_seconds error_message source_count triggered_by "
            "staged_source_ids created_at"
        ),
    },
    "vrt_source_links": {
        "carried": "vrt_dataset_id source_dataset_id position",
        "rebuilt": "id created_at",
    },
    "workspace_export_files": {
        "omitted": "export_id position path storage_key size sha256 tenant_id",
    },
    "workspace_exports": {
        "omitted": (
            "id job_id requested_by api_key_id tenant_id selection "
            "include_originals status report refusal error_code error_message "
            "requested_at started_at finished_at failed_at downloaded_at expires_at"
        ),
    },
    "workspace_import_files": {
        "omitted": "import_id position path size sha256 part_size tenant_id",
    },
    "workspace_import_items": {
        "carried": (
            "kind target_id creates status name intended lineage authorship "
            "target_stamp"
        ),
        "omitted": "import_id source_id reason storage_keys finished_at tenant_id",
    },
    "workspace_imports": {
        "omitted": (
            "id job_id requested_by api_key_id tenant_id package_digest run "
            "source_instance source_url format_version mapping plan_digest status "
            "report refusal error_code error_message created_at updated_at "
            "started_at finished_at"
        ),
    },
}

# Carried text columns a marker can't stand in for: a value from a fixed list,
# a storage key or address that becomes a file, or a column a check reads.
FIXED = {
    ("records", "visibility"),
    ("records", "record_status"),
    ("records", "record_type"),
    ("records", "language"),
    ("records", "update_frequency"),
    ("records", "sensitivity_classification"),
    ("datasets", "geometry_type"),
    ("datasets", "source_format"),
    ("datasets", "retention_column"),
    ("record_contacts", "role"),
    ("record_keywords", "keyword_type"),
    ("record_translations", "language"),
    ("record_distributions", "distribution_type"),
    ("attribute_metadata", "domain_type"),
    ("attribute_metadata", "semantic_role"),
    ("raster_assets", "asset_uri"),
    ("raster_assets", "sha256"),
    ("raster_assets", "source_sha256"),
    ("raster_assets", "dtype"),
    ("raster_assets", "nodata"),
    ("raster_assets", "vrt_type"),
    ("raster_assets", "resolution_strategy"),
    ("dataset_assets", "key"),
    ("dataset_assets", "href"),
    ("dataset_relationships", "source_column"),
    ("dataset_relationships", "target_column"),
    ("dataset_relationships", "relationship_type"),
    ("maps", "basemap_style"),
    ("maps", "visibility"),
    ("map_layers", "layer_type"),
    ("map_icon_assets", "media_type"),
    ("map_icon_assets", "storage_key"),
    ("stories", "visibility"),
    ("story_assets", "storage_key"),
    ("workspace_import_items", "kind"),
    ("workspace_import_items", "status"),
}


def _listed(table: str) -> list[str]:
    return [c for part in COLUMNS[table].values() for c in part.split()]


async def test_every_catalog_column_is_listed_once(test_db_session):
    rows = await test_db_session.execute(
        text(
            "SELECT c.table_name, c.column_name FROM information_schema.columns c "
            "JOIN information_schema.tables t USING (table_schema, table_name) "
            "WHERE c.table_schema = 'catalog' AND t.table_type = 'BASE TABLE' "
            "ORDER BY c.table_name, c.ordinal_position"
        )
    )
    actual: dict[str, list[str]] = {}
    for table, column in rows:
        actual.setdefault(table, []).append(column)
    assert {t: c for t, c in actual.items() if t not in COLUMNS} == {}
    assert set(COLUMNS) - set(actual) == set()
    for table, columns in actual.items():
        listed = _listed(table)
        assert len(listed) == len(set(listed)), table
        assert sorted(listed) == sorted(columns), table


async def _carried_text(session) -> list[tuple[str, str]]:
    rows = await session.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'catalog' "
            "AND data_type IN ('text', 'character varying') "
            "ORDER BY table_name, ordinal_position"
        )
    )
    return [
        (table, column)
        for table, column in rows
        if column in COLUMNS.get(table, {}).get("carried", "").split()
        and (table, column) not in FIXED
    ]


async def test_each_carried_text_column_reaches_the_package(
    test_db_session, monkeypatch, client, admin_auth_header
):
    async with made_here(test_db_session, monkeypatch) as (_admin, made):
        await _every_carried_text_column(
            test_db_session, made, client, admin_auth_header
        )


async def _every_carried_text_column(session, made, client, admin_auth_header):
    _headers, owner = await create_user(client, admin_auth_header, "admin")
    owner = uuid.UUID(owner)
    dataset = await vector_dataset(session, owner)
    made["datasets"].append(dataset.id)
    ids = {"dataset": dataset.id, "record": dataset.record_id, "owner": owner}
    run_sql = session.execute

    async def one(sql: str, **params) -> uuid.UUID:
        return (await run_sql(text(sql), params)).scalar_one()

    for sql in (
        "INSERT INTO catalog.record_contacts (record_id, role) VALUES (:r, 'owner')",
        "INSERT INTO catalog.record_keywords (record_id, keyword) VALUES (:r, 'k')",
        "INSERT INTO catalog.record_translations (record_id, language, title) "
        "VALUES (:r, 'fr', 't')",
        "INSERT INTO catalog.record_distributions (record_id, distribution_type, "
        "format, url) VALUES (:r, 'download', 'csv', 'u')",
        "INSERT INTO catalog.attribute_metadata (dataset_id, field_name) "
        "VALUES (:d, 'name')",
    ):
        await run_sql(text(sql), {"r": ids["record"], "d": ids["dataset"]})
    ids["relationship"] = await one(
        "INSERT INTO catalog.dataset_relationships (source_dataset_id, "
        "target_dataset_id, source_column, target_column) "
        "VALUES (:r, :r, 'name', 'name') RETURNING id",
        r=ids["record"],
    )
    ids["collection"] = await one(
        "INSERT INTO catalog.collections (name, created_by) VALUES ('c', :o) "
        "RETURNING id",
        o=owner,
    )
    await run_sql(
        text(
            "INSERT INTO catalog.collection_datasets (collection_id, dataset_id) "
            "VALUES (:c, :d)"
        ),
        {"c": ids["collection"], "d": ids["dataset"]},
    )
    ids["role"] = await one(
        "INSERT INTO catalog.roles (name) VALUES (:n) RETURNING id",
        n=f"wsx_{uuid.uuid4().hex[:8]}",
    )
    ids["group"] = await one(
        "INSERT INTO catalog.groups (name) VALUES (:n) RETURNING id",
        n=f"wsx_{uuid.uuid4().hex[:8]}",
    )
    for sql in (
        "INSERT INTO catalog.dataset_grants (dataset_id, role_id) VALUES (:d, :role)",
        "INSERT INTO catalog.group_members (group_id, user_id) VALUES (:g, :o)",
        "INSERT INTO catalog.dataset_group_grants (dataset_id, group_id) "
        "VALUES (:d, :g)",
    ):
        await run_sql(
            text(sql),
            {"d": ids["dataset"], "role": ids["role"], "g": ids["group"], "o": owner},
        )
    icon_key = f"map-icons/{uuid.uuid4()}.png"
    await get_storage().put(icon_key, b"icon")
    ids["icon"] = await one(
        "INSERT INTO catalog.map_icon_assets (name, slug, media_type, storage_key, "
        "size_bytes, created_by) VALUES ('i', :s, 'image/png', :k, 4, :o) "
        "RETURNING id",
        s=f"wsx-{uuid.uuid4().hex[:8]}",
        k=icon_key,
        o=owner,
    )
    map_ = Map(name="m", created_by=owner)
    session.add(map_)
    await session.flush()
    layer = MapLayer(
        map_id=map_.id, dataset_id=ids["dataset"], sort_order=0, paint={}, layout={}
    )
    story = Story(
        title="s",
        created_by=owner,
        draft={"chapters": [{"scene": {"map_id": str(map_.id)}}]},
    )
    session.add_all([layer, story])
    await session.flush()
    image_key = f"stories/{story.id}/a.png"
    await get_storage().put(image_key, b"image")
    session.add(
        StoryAsset(
            story_id=story.id, storage_key=image_key, byte_size=5, width=1, height=1
        )
    )
    ids.update(map=map_.id, layer=layer.id, story=story.id, held=uuid.uuid4())
    made["maps"].append(map_.id)
    made["stories"].append(story.id)
    ids["import"] = await one(
        "INSERT INTO catalog.workspace_imports (package_digest, format_version, "
        "status) VALUES (:d, '1.0', 'complete') RETURNING id",
        d="1" * 64,
    )
    await run_sql(
        text(
            "INSERT INTO catalog.workspace_import_items (import_id, kind, source_id, "
            "target_id, status, intended) VALUES (:i, 'collection', :s, :t, 'held', "
            "CAST(:it AS jsonb))"
        ),
        {
            "i": ids["import"],
            "s": uuid.uuid4(),
            "t": ids["held"],
            "it": json.dumps({"owner": str(owner), "datasets": [str(ids["dataset"])]}),
        },
    )
    rows = {
        "records": ("id", "record"),
        "datasets": ("id", "dataset"),
        "record_contacts": ("record_id", "record"),
        "record_keywords": ("record_id", "record"),
        "record_translations": ("record_id", "record"),
        "record_distributions": ("record_id", "record"),
        "attribute_metadata": ("dataset_id", "dataset"),
        "dataset_relationships": ("id", "relationship"),
        "collections": ("id", "collection"),
        "roles": ("id", "role"),
        "groups": ("id", "group"),
        "users": ("id", "owner"),
        "maps": ("id", "map"),
        "map_layers": ("id", "layer"),
        "map_icon_assets": ("id", "icon"),
        "stories": ("id", "story"),
        "workspace_import_items": ("target_id", "held"),
    }
    markers: dict[tuple[str, str], str] = {}
    try:
        for index, (table, column) in enumerate(await _carried_text(session)):
            marker = f"mk{index:03d}{uuid.uuid4().hex[:6]}"
            markers[table, column] = marker
            key, name = rows[table]
            await run_sql(
                text(f"UPDATE catalog.{table} SET {column} = :m WHERE {key} = :id"),
                {"m": marker, "id": ids[name]},
            )
        # The layer uses the icon by its slug, with the sprite prefix.
        await run_sql(
            text(
                "UPDATE catalog.map_layers SET layout = CAST(:l AS jsonb) WHERE id = :id"
            ),
            {
                "l": json.dumps(
                    {"icon-image": "geolens:" + markers["map_icon_assets", "slug"]}
                ),
                "id": ids["layer"],
            },
        )
        await session.commit()

        export = await queue(session, ids["owner"], [ids["story"]])
        await run(export)

        assert (await state(session, export[0])).status == "ready"
        package = every_byte(await read_package(session, export[0]))
        missing = [where for where, m in markers.items() if m.encode() not in package]
        assert missing == []
    finally:
        await session.rollback()
        for sql in (
            "DELETE FROM catalog.workspace_imports WHERE id = :i",
            "DELETE FROM catalog.collections WHERE id = :c",
            "DELETE FROM catalog.map_icon_assets WHERE id = :icon",
            "DELETE FROM catalog.dataset_grants WHERE role_id = :role",
            "DELETE FROM catalog.roles WHERE id = :role",
            "DELETE FROM catalog.groups WHERE id = :g",
        ):
            await run_sql(
                text(sql),
                {
                    "i": ids.get("import"),
                    "c": ids.get("collection"),
                    "icon": ids.get("icon"),
                    "role": ids.get("role"),
                    "g": ids.get("group"),
                },
            )
        await session.commit()
