from typing import Literal, cast

OGCRecordPropertiesAttentionReasonsType0Item = Literal[
    "refresh_blocked",
    "refresh_failed",
    "source_inaccessible",
    "source_missing",
    "source_overdue",
]

OGC_RECORD_PROPERTIES_ATTENTION_REASONS_TYPE_0_ITEM_VALUES: set[
    OGCRecordPropertiesAttentionReasonsType0Item
] = {
    "refresh_blocked",
    "refresh_failed",
    "source_inaccessible",
    "source_missing",
    "source_overdue",
}


def check_ogc_record_properties_attention_reasons_type_0_item(
    value: str,
) -> OGCRecordPropertiesAttentionReasonsType0Item:
    if value in OGC_RECORD_PROPERTIES_ATTENTION_REASONS_TYPE_0_ITEM_VALUES:
        return cast(OGCRecordPropertiesAttentionReasonsType0Item, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {OGC_RECORD_PROPERTIES_ATTENTION_REASONS_TYPE_0_ITEM_VALUES!r}"
    )
