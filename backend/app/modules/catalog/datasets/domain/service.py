"""Dataset operations for callers outside the domain.

The service modules may import each other. External callers use this façade
so splitting a module leaves their imports intact.
"""

from app.modules.catalog.datasets.domain._sql_safety import (
    _safe_table_ref,  # noqa: F401 -- re-exported for tests/test_sql_safety.py
)
from app.modules.catalog.datasets.domain.column_stats import (
    is_aggregate_number_type,
    is_date_type,
)
from app.modules.catalog.datasets.domain.service_analysis import (
    PREVIEW_FEATURE_CAP,
    build_preview_sql,
    compile_layer_filter,
    preview_slot_bound,
    resolve_source_feature_count,
    run_analysis_preview,
)
from app.modules.catalog.datasets.domain.service_create import (
    admit_registrar,
    create_dataset,
    create_empty_dataset,
)
from app.modules.catalog.datasets.domain.service_lifecycle import (
    DatasetDeletion,
    DatasetTitleMismatchError,
    DependentVrtError,
    delete_dataset,
    get_dataset_versions,
    reap_managed_storage,
)
from app.modules.catalog.datasets.domain.service_metadata import (
    compute_schema_diff,
    dataset_publication_refusal,
    defer_metadata_embedding,
    get_attribute,
    list_attributes,
    refuse_stranding_shared_maps,
    reset_attribute,
    sample_example_values,
    update_attribute,
    update_manifest_attributes,
    ValueLabelsOverBudget,
    update_user_metadata,
)
from app.modules.catalog.datasets.domain.service_previous_version import (
    PreviousVersionRefused,
    admit_restore,
    drop_previous_version,
)
from app.modules.catalog.datasets.domain.service_query import (
    InvalidSortColumn,
    get_dataset,
    get_dataset_detail,
    get_dataset_rows,
    get_datasets_list,
    get_pointcloud_pointer,
    get_row_bboxes,
    get_tileset_href,
    is_sortable_column,
    list_datasets,
    nulls_last_keyset,
    sortable_columns,
)
from app.modules.catalog.datasets.domain.service_sharing import (
    GroupNotJoinedError,
    UnknownGroupsError,
    apply_manifest_dataset_groups,
    dataset_groups,
    dataset_share_refusal,
    manifest_dataset_group_names,
    plan_manifest_dataset_groups,
    lock_dataset_share,
    set_dataset_groups,
)
from app.modules.catalog.datasets.domain.service_relationships import (
    auto_detect_relationships,
    create_relationship,
    delete_relationship,
    get_related_datasets,
    get_related_records,
    get_relationship_datasets,
    list_relationships,
    list_relationships_with_total,
    validate_relationship_columns,
)

__all__ = [
    "DatasetDeletion",
    "reap_managed_storage",
    "DatasetTitleMismatchError",
    "DependentVrtError",
    "GroupNotJoinedError",
    "InvalidSortColumn",
    "PREVIEW_FEATURE_CAP",
    "PreviousVersionRefused",
    "admit_restore",
    "auto_detect_relationships",
    "build_preview_sql",
    "compile_layer_filter",
    "compute_schema_diff",
    "admit_registrar",
    "create_dataset",
    "create_empty_dataset",
    "create_relationship",
    "dataset_groups",
    "defer_metadata_embedding",
    "delete_dataset",
    "delete_relationship",
    "drop_previous_version",
    "get_attribute",
    "get_dataset",
    "get_dataset_detail",
    "get_dataset_rows",
    "get_dataset_versions",
    "get_datasets_list",
    "get_pointcloud_pointer",
    "get_row_bboxes",
    "get_tileset_href",
    "get_related_datasets",
    "get_related_records",
    "get_relationship_datasets",
    "list_attributes",
    "list_datasets",
    "preview_slot_bound",
    "is_sortable_column",
    "is_aggregate_number_type",
    "is_date_type",
    "nulls_last_keyset",
    "sortable_columns",
    "list_relationships",
    "list_relationships_with_total",
    "validate_relationship_columns",
    "refuse_stranding_shared_maps",
    "reset_attribute",
    "sample_example_values",
    "lock_dataset_share",
    "set_dataset_groups",
    "manifest_dataset_group_names",
    "apply_manifest_dataset_groups",
    "dataset_publication_refusal",
    "dataset_share_refusal",
    "plan_manifest_dataset_groups",
    "resolve_source_feature_count",
    "run_analysis_preview",
    "UnknownGroupsError",
    "update_attribute",
    "update_manifest_attributes",
    "ValueLabelsOverBudget",
    "update_user_metadata",
]
