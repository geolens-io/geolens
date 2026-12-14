"""Lexical results, totals and facets must describe the same visible datasets."""

import uuid

import pytest

from app.modules.auth.models import Group, GroupMember, User
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
    RecordContact,
    RecordKeyword,
    RecordTranslation,
)
from app.modules.catalog.search import service


@pytest.mark.anyio
async def test_lexical_matches_respect_the_same_audience_in_results_and_facets(
    test_db_session,
):
    session = test_db_session
    slug = uuid.uuid4().hex
    owner, member, outsider, admin = [User(username=uuid.uuid4().hex) for _ in range(4)]
    group = Group(name=slug)
    session.add_all([owner, member, outsider, admin, group])
    await session.flush()
    session.add(GroupMember(group_id=group.id, user_id=member.id))

    session.add(
        Record(
            title="Unrelated",
            visibility="public",
            record_status="published",
            dataset=Dataset(table_name=f"ds_{slug}_unrelated"),
        )
    )
    keyword = f"Blueheron{slug}"
    datasets = {}
    for label in ("public", "internal", "restricted", "private", "unshared"):
        dataset = Dataset(table_name=f"ds_{slug}_{label}", srid=4326)
        datasets[label] = dataset
        session.add(
            Record(
                title=f"Rivière{slug} {label}",
                source_organization=label,
                created_by=None if label == "unshared" else owner.id,
                visibility="private" if label == "unshared" else label,
                record_status="published",
                translations=[
                    RecordTranslation(
                        language="fr", title=f"Traduit{slug}", summary=f"Éléphant{slug}"
                    )
                ],
                keywords=[
                    RecordKeyword(keyword=keyword, keyword_type="theme"),
                    RecordKeyword(keyword=f"{keyword} team", keyword_type="theme"),
                ],
                contacts=[RecordContact(role="author", name=f"Contact{slug}son")],
                dataset=dataset,
            )
        )
    await session.flush()
    session.add(
        DatasetGroupGrant(dataset_id=datasets["restricted"].id, group_id=group.id)
    )
    await session.flush()

    signed_in = ["internal", "public"]
    shared = [*signed_in, "restricted"]
    for user, roles, visible in (
        (None, set(), ["public"]),
        (outsider, {"viewer"}, signed_in),
        (member, {"viewer"}, shared),
        (owner, {"editor"}, [*shared, "private"]),
        (admin, {"admin"}, list(datasets)),
    ):
        # Equal relevance scores use descending record ID as the tiebreaker.
        expected = sorted(
            (datasets[label] for label in visible),
            key=lambda dataset: dataset.record_id,
            reverse=True,
        )
        expected_ids = [dataset.id for dataset in expected]
        for query in (
            f"riviere{slug}",
            f"traduit{slug} OR absent{slug}",
            f"elephant{slug}",
            keyword,
            f"contact{slug}",
        ):
            filters = service.SearchFilters(q=query)
            rows, total = await service.search_datasets(
                session, user, roles, filters, embedding=None
            )
            facets = await service.get_facet_counts(
                session, user, roles, filters, embedding=None
            )
            assert [row.id for row in rows] == expected_ids, (query, visible)
            assert total == len(visible), (query, visible)
            assert facets == {
                "record_type": {"vector_dataset": total},
                "keywords": [
                    {"value": keyword, "count": total},
                    {"value": f"{keyword} team", "count": total},
                ],
                "source_organization": [
                    {"value": label, "count": 1} for label in sorted(visible)
                ],
                "srid": [{"value": "4326", "count": total}],
                "collections": [],
            }, (query, visible)
