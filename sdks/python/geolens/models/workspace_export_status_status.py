from typing import Literal, cast

WorkspaceExportStatusStatus = Literal[
    "cancelled", "expired", "failed", "queued", "ready", "refused", "running"
]

WORKSPACE_EXPORT_STATUS_STATUS_VALUES: set[WorkspaceExportStatusStatus] = {
    "cancelled",
    "expired",
    "failed",
    "queued",
    "ready",
    "refused",
    "running",
}


def check_workspace_export_status_status(value: str) -> WorkspaceExportStatusStatus:
    if value in WORKSPACE_EXPORT_STATUS_STATUS_VALUES:
        return cast(WorkspaceExportStatusStatus, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {WORKSPACE_EXPORT_STATUS_STATUS_VALUES!r}"
    )
