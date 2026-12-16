"""Drop the account name from generated analysis lineage sentences.

The analysis tools wrote ``..., created by <account> on <date>.`` into
``records.lineage_summary``, which anyone who can read the output reads and
searches. Only a sentence still in its generated form is rewritten: it starts
with one of the analysis phrases, ends with that clause, and its date is the
one ``derived_from`` records, so a sentence a person rewrote is left alone.
The search vector and its index follow the column. Embeddings are kept: a
vector shows no name, and the next metadata edit renews it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0119_lineage_drop_account_name"
down_revision = "0118_refresh_window_indexes"
branch_labels = None
depends_on = None

# A user name may hold spaces and commas, so the account is everything after
# the sentence's last ", created by ": the greedy prefix takes the rest.
_SENTENCE = r"^(.*), created by .+ on ([0-9]{4}-[0-9]{2}-[0-9]{2})\.$"
# A rewritten sentence whose source title holds ", created by " still matches
# _SENTENCE, so a second run skips sentences already in the new form.
_DONE = r", created on [0-9]{4}-[0-9]{2}-[0-9]{2}\.$"
_PHRASE = (
    r"^(?:Buffered from |Centroids computed from |Clipped from |Dissolved from "
    r"|Joined from |Intersected from |Selected from |Measurements computed from "
    r"|[A-Z][a-z ]* applied to )"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # The rewrite changes nothing anyone edited, so the trigger that stamps
    # updated_at on every update is paused for it.
    op.execute("ALTER TABLE catalog.records DISABLE TRIGGER trg_records_updated_at")
    op.get_bind().execute(
        sa.text("""
            UPDATE catalog.records
            SET lineage_summary = regexp_replace(
                lineage_summary, :sentence, '\\1, created on \\2.'
            )
            WHERE derived_from IS NOT NULL
              AND lineage_summary ~ :phrase
              AND lineage_summary ~ :sentence
              AND lineage_summary !~ :done
              AND regexp_replace(lineage_summary, :sentence, '\\2')
                  = left(derived_from->>'created_at', 10)
        """),
        {"sentence": _SENTENCE, "phrase": _PHRASE, "done": _DONE},
    )
    op.execute("ALTER TABLE catalog.records ENABLE TRIGGER trg_records_updated_at")


def downgrade() -> None:
    """The account names are not restored: the text stays as it is."""
