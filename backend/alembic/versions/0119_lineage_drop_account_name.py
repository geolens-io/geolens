"""Drop the account name from generated analysis lineage sentences.

The analysis tools wrote ``..., created by <account> on <date>.`` into
``records.lineage_summary``, which anyone who can read the output reads and
searches. Only a sentence still in its generated form is rewritten: the text
before the account must be the phrase ``derived_from`` describes (operation,
parameters and filter columns, with dataset titles in quotes), and the date
must be the one it records, so a sentence a person edited is left alone. The
search vector and its index follow the column. Embeddings are kept: a vector
shows no name, and the next metadata edit renews it.
"""

import json
import re

import sqlalchemy as sa
from alembic import op

revision = "0119_lineage_drop_account_name"
down_revision = "0118_refresh_window_indexes"
branch_labels = None
depends_on = None

# Titles are the only free text in a generated sentence. With the rest of the
# phrase fixed by derived_from, the account is everything between it and the
# date, whatever delimiters a title or a user name holds.
_SOURCE = r'(?:".*?"|an unnamed dataset)'
_TARGET = r'(?:".*?"|another layer|an unnamed dataset)'
_MAX_FILTER_COLUMNS = 5


# The helpers below copy the generator in app/processing/analysis/provenance.py
# as it wrote these sentences; a migration must not follow later edits to it.
def _metres(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return f"{value} m"
    return f"{repr(number).removesuffix('.0')} m"


def _filter_columns(node, found: list) -> list:
    if isinstance(node, dict):
        name = node.get("property")
        if isinstance(name, str) and name not in found:
            found.append(name)
        for value in node.values():
            _filter_columns(value, found)
    elif isinstance(node, list):
        for value in node:
            _filter_columns(value, found)
    return found


def _filter_clause(source_filter) -> str:
    if not source_filter:
        return ""
    columns = _filter_columns(source_filter, [])
    if not columns or len(columns) > _MAX_FILTER_COLUMNS:
        return ", using a filtered subset of its features"
    named = (
        columns[0]
        if len(columns) == 1
        else f"{', '.join(columns[:-1])} and {columns[-1]}"
    )
    return f", using its features filtered on {named}"


def _phrase(operation: str, params: dict) -> str:
    """The operation phrase as a pattern, with its titles left open."""
    drawn = params.get("mask_source") != "layer"
    if operation == "buffer":
        distance = params.get("distance_meters")
        tail = "" if distance is None else re.escape(f" by {_metres(distance)}")
        return f"Buffered from {_SOURCE}{tail}"
    if operation == "clip":
        return f"Clipped from {_SOURCE} to {'a drawn area' if drawn else _TARGET}"
    if operation == "select_by_location":
        return f"Selected from {_SOURCE} by {'a drawn area' if drawn else _TARGET}"
    if operation == "dissolve":
        by_field = params.get("by_field")
        tail = re.escape(f"by {by_field}") if by_field else "into a single feature"
        return f"Dissolved from {_SOURCE} {tail}"
    fixed = {
        "centroid": f"Centroids computed from {_SOURCE}",
        "spatial_join": f"Joined from {_SOURCE} against {_TARGET}",
        "intersect": f"Intersected from {_SOURCE} with {_TARGET}",
        "measure": f"Measurements computed from {_SOURCE}",
    }
    if operation in fixed:
        return fixed[operation]
    label = operation.replace("_", " ").capitalize()
    return f"{re.escape(label)} applied to {_SOURCE}"


def _without_account(lineage: str, derived) -> str | None:
    """The sentence without its account, or None unless it is generated."""
    if not isinstance(derived, dict):
        return None
    operation = derived.get("operation")
    day = str(derived.get("created_at") or "")[:10]
    if not isinstance(operation, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return None
    params = derived.get("params")
    params = params if isinstance(params, dict) else {}
    prefix = _phrase(operation, params) + re.escape(
        _filter_clause(derived.get("source_filter"))
    )
    # The account stops at the first " on <day>.", so a sentence a person
    # added after the generated one is never taken for part of the account.
    match = re.fullmatch(
        f"({prefix}), created by (?:(?! on {day}\\.).)+ on {day}\\.",
        lineage,
        flags=re.DOTALL,
    )
    return f"{match.group(1)}, created on {day}." if match else None


def _rewrite(bind, rows) -> None:
    """Write each generated sentence in ``rows`` without its account.

    The previous release keeps serving metadata edits during the upgrade, so a
    row whose text changed after it was read is left as it now stands.
    """
    updates = []
    for row in rows:
        rewritten = _without_account(row.lineage_summary, json.loads(row.derived))
        if rewritten is not None:
            updates.append(
                {"id": row.id, "old": row.lineage_summary, "lineage": rewritten}
            )
    if not updates:
        return
    # The rewrite changes nothing anyone edited, so the trigger that stamps
    # updated_at on every update is paused for it.
    bind.execute(
        sa.text("ALTER TABLE catalog.records DISABLE TRIGGER trg_records_updated_at")
    )
    bind.execute(
        sa.text(
            "UPDATE catalog.records SET lineage_summary = :lineage "
            "WHERE id = :id AND lineage_summary = :old"
        ),
        updates,
    )
    bind.execute(
        sa.text("ALTER TABLE catalog.records ENABLE TRIGGER trg_records_updated_at")
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # PostgreSQL must reject a filtered scan before Alembic stamps a partial rewrite.
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, lineage_summary, derived_from::text AS derived "
            "FROM catalog.records WHERE derived_from IS NOT NULL "
            "AND lineage_summary LIKE '%, created by %'"
        )
    ).all()
    _rewrite(bind, rows)


def downgrade() -> None:
    """The account names are not restored: the text stays as it is."""
