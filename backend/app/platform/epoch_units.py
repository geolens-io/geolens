"""Units that mark an integer column as a Unix timestamp."""

# Any other units text is free-form and never read by the viewers.
EPOCH_UNITS = ("epoch_seconds", "epoch_milliseconds")
EPOCH_COLUMN_TYPES = ("smallint", "integer", "bigint")


def epoch_units_apply(
    data_type: str | None, role: str | None, units: str | None
) -> bool:
    """Whether the column is marked as a timestamp: an integer, temporal, epoch units."""
    return (
        units in EPOCH_UNITS and role == "temporal" and data_type in EPOCH_COLUMN_TYPES
    )
