from typing import Literal, cast

WorkspaceExportResultStatus = Literal[
    "cancelled", "expired", "failed", "queued", "ready", "refused", "running"
]

WORKSPACE_EXPORT_RESULT_STATUS_VALUES: set[WorkspaceExportResultStatus] = {
    "cancelled",
    "expired",
    "failed",
    "queued",
    "ready",
    "refused",
    "running",
}


def check_workspace_export_result_status(value: str) -> WorkspaceExportResultStatus:
    if value in WORKSPACE_EXPORT_RESULT_STATUS_VALUES:
        return cast(WorkspaceExportResultStatus, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {WORKSPACE_EXPORT_RESULT_STATUS_VALUES!r}"
    )
