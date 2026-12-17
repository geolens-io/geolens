from typing import Literal, cast

ManifestMessagePartType0 = Literal["basemap", "bookmarks", "view"]

MANIFEST_MESSAGE_PART_TYPE_0_VALUES: set[ManifestMessagePartType0] = {
    "basemap",
    "bookmarks",
    "view",
}


def check_manifest_message_part_type_0(value: str) -> ManifestMessagePartType0:
    if value in MANIFEST_MESSAGE_PART_TYPE_0_VALUES:
        return cast(ManifestMessagePartType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {MANIFEST_MESSAGE_PART_TYPE_0_VALUES!r}"
    )
