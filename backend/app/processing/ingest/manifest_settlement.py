"""Decide how a manifest entry relates to the job found under its key lock."""

from __future__ import annotations

from typing import Literal

from app.core.identity import Identity
from app.platform.jobs.models import IngestJob
from app.processing.ingest.manifest_dataset_fields import (
    KEY_NOT_WRITABLE,
    ManifestEntryFields,
    ManifestEntryRefused,
)
from app.processing.ingest.manifest_publication import (
    accepted_run_retried,
    changes_only_sharing,
    intent_required_message,
)
from app.processing.ingest.manifest_schemas import (
    ManifestDataset,
    ManifestMessage,
    ManifestPublication,
)
from app.processing.ingest.manifest_sources import ManifestSourceError, repeated_entry

# One wording for every refusal of a key the caller doesn't own, so the answer
# never says whether the key's dataset is visible to the caller.
MANIFEST_KEY_NOT_OWNED = (
    "This manifest key belongs to a dataset or apply you don't own. "
    "Use a different key, or have the dataset transferred to you first."
)


def key_not_owned() -> ManifestEntryRefused:
    """A050 with the one wording every not-owned refusal shares."""
    return ManifestEntryRefused(
        [
            ManifestMessage(
                code=KEY_NOT_WRITABLE,
                severity="error",
                message=MANIFEST_KEY_NOT_OWNED,
                fix=(
                    "Publish as new with a new key, or ask an admin to transfer "
                    "the dataset to you."
                ),
            )
        ]
    )


def dataset_key_in_use() -> ManifestEntryRefused:
    return ManifestEntryRefused(
        [
            ManifestMessage(
                code=KEY_NOT_WRITABLE,
                severity="error",
                message="This dataset key is already in use.",
                fix="Use a different key for the new dataset.",
            )
        ]
    )


EntryAction = Literal[
    "create", "update", "share", "skip_complete", "skip_accepted", "skip_in_flight"
]


def classify_entry(
    entry: ManifestDataset,
    fingerprint: str,
    user: Identity,
    fields: ManifestEntryFields | None,
    job: IngestJob | None,
    *,
    in_flight: bool,
) -> tuple[EntryAction, ManifestPublication | None]:
    """Choose the next step and the intent to judge without changing the entry.

    An in-flight retry inherits the job's intent when the caller omitted it.
    A sharing change still needs a live check for intervening data changes.
    """
    if job is None:
        if entry.publication is None:
            raise ManifestEntryRefused([intent_required_message(entry)])
        return "create", entry.publication

    stored = job.user_metadata or {}
    repeated = repeated_entry(entry, fingerprint, stored)
    if in_flight:
        # Only the held run's submitter may learn whether another user's
        # acceptance job matches this entry.
        if job.created_by != user.id:
            if repeated is None or not accepted_run_retried(user, fields, job):
                raise key_not_owned()
            return "skip_accepted", repeated.publication
        if repeated is None:
            raise ManifestSourceError(
                "Manifest dataset key already has an in-flight apply"
            )
        return "skip_in_flight", repeated.publication

    if repeated is not None:
        return "skip_complete", entry.publication
    if fields is not None and changes_only_sharing(entry, stored):
        return "share", entry.publication
    return "update", entry.publication
