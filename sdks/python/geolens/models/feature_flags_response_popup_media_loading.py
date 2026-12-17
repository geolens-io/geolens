from typing import Literal, cast

FeatureFlagsResponsePopupMediaLoading = Literal["always", "ask", "auto"]

FEATURE_FLAGS_RESPONSE_POPUP_MEDIA_LOADING_VALUES: set[
    FeatureFlagsResponsePopupMediaLoading
] = {
    "always",
    "ask",
    "auto",
}


def check_feature_flags_response_popup_media_loading(
    value: str,
) -> FeatureFlagsResponsePopupMediaLoading:
    if value in FEATURE_FLAGS_RESPONSE_POPUP_MEDIA_LOADING_VALUES:
        return cast(FeatureFlagsResponsePopupMediaLoading, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {FEATURE_FLAGS_RESPONSE_POPUP_MEDIA_LOADING_VALUES!r}"
    )
