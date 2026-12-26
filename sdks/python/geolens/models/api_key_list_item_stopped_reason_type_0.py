from typing import Literal, cast

ApiKeyListItemStoppedReasonType0 = Literal[
    "account_changed", "account_inactive", "expired", "revoked"
]

API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES: set[
    ApiKeyListItemStoppedReasonType0
] = {
    "account_changed",
    "account_inactive",
    "expired",
    "revoked",
}


def check_api_key_list_item_stopped_reason_type_0(
    value: str,
) -> ApiKeyListItemStoppedReasonType0:
    if value in API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES:
        return cast(ApiKeyListItemStoppedReasonType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES!r}"
    )
