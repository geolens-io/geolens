from typing import Literal, cast

AdminApiKeyListItemStoppedReasonType0 = Literal[
    "account_changed", "account_inactive", "expired", "revoked"
]

ADMIN_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES: set[
    AdminApiKeyListItemStoppedReasonType0
] = {
    "account_changed",
    "account_inactive",
    "expired",
    "revoked",
}


def check_admin_api_key_list_item_stopped_reason_type_0(
    value: str,
) -> AdminApiKeyListItemStoppedReasonType0:
    if value in ADMIN_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES:
        return cast(AdminApiKeyListItemStoppedReasonType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {ADMIN_API_KEY_LIST_ITEM_STOPPED_REASON_TYPE_0_VALUES!r}"
    )
