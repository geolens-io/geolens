from typing import Literal, cast

ArchiveHoldResponseState = Literal["archived", "held", "not_held", "owed", "released"]

ARCHIVE_HOLD_RESPONSE_STATE_VALUES: set[ArchiveHoldResponseState] = {
    "archived",
    "held",
    "not_held",
    "owed",
    "released",
}


def check_archive_hold_response_state(value: str) -> ArchiveHoldResponseState:
    if value in ARCHIVE_HOLD_RESPONSE_STATE_VALUES:
        return cast(ArchiveHoldResponseState, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {ARCHIVE_HOLD_RESPONSE_STATE_VALUES!r}"
    )
