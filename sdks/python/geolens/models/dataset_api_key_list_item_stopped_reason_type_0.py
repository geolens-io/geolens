from typing import Literal, cast

DatasetApiKeyListItemStoppedReasonType0 = Literal[
    "account_changed", "account_inactive", "expired", "revoked"
]

DATASET_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES: set[
    DatasetApiKeyListItemStoppedReasonType0
] = {
    "account_changed",
    "account_inactive",
    "expired",
    "revoked",
}


def check_dataset_api_key_list_item_stopped_reason_type_0(
    value: str,
) -> DatasetApiKeyListItemStoppedReasonType0:
    if value in DATASET_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES:
        return cast(DatasetApiKeyListItemStoppedReasonType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {DATASET_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES!r}"
    )
