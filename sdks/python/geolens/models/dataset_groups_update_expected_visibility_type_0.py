from typing import Literal, cast

DatasetGroupsUpdateExpectedVisibilityType0 = Literal[
    "internal", "private", "public", "restricted"
]

DATASET_GROUPS_UPDATE_EXPECTED_VISIBILITY_TYPE_0_VALUES: set[
    DatasetGroupsUpdateExpectedVisibilityType0
] = {
    "internal",
    "private",
    "public",
    "restricted",
}


def check_dataset_groups_update_expected_visibility_type_0(
    value: str,
) -> DatasetGroupsUpdateExpectedVisibilityType0:
    if value in DATASET_GROUPS_UPDATE_EXPECTED_VISIBILITY_TYPE_0_VALUES:
        return cast(DatasetGroupsUpdateExpectedVisibilityType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {DATASET_GROUPS_UPDATE_EXPECTED_VISIBILITY_TYPE_0_VALUES!r}"
    )
