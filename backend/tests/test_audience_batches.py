"""Batched audience checks keep each authority predicate's own bound values
and stay under the driver's bound-parameter limit."""

import uuid

import pytest
from sqlalchemy import bindparam
from sqlalchemy.dialects import postgresql

from app.modules.catalog import authorization
from app.platform.extensions import (
    DefaultPermissionExtension,
    RecordAudience,
    RecordAudienceQuery,
)

A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
C = uuid.UUID("00000000-0000-0000-0000-00000000000c")
D = uuid.UUID("00000000-0000-0000-0000-00000000000d")


class _Recording:
    """Stands in for the session: records each statement and returns no rows."""

    def __init__(self):
        self.params = []

    def _record(self, statement):
        compiled = statement.compile(
            dialect=postgresql.asyncpg.dialect(),
            compile_kwargs={"render_postcompile": True},
        )
        self.params.append(compiled.params)
        return self

    async def execute(self, statement):
        return self._record(statement)

    async def scalars(self, statement):
        return self._record(statement)

    def all(self):
        return []


class _FixedBindName(DefaultPermissionExtension):
    """Admits the query's owner through a bind name every dataset shares."""

    async def record_audience(self, query, user_cls, *, grant_cls=None):
        return RecordAudience(
            users=user_cls.id == bindparam("owner", query.owner_id),
            includes_anonymous=False,
        )


class _LargeInList(DefaultPermissionExtension):
    """Admits 300 accounts per dataset through an ``IN`` list."""

    async def record_audience(self, query, user_cls, *, grant_cls=None):
        return RecordAudience(
            users=user_cls.id.in_([uuid.uuid4() for _ in range(300)]),
            includes_anonymous=False,
        )


def _question(owner_id):
    return RecordAudienceQuery(
        dataset_id=None,
        record_id=None,
        owner_id=owner_id,
        visibility="internal",
        record_status="published",
    )


def _bound(db):
    return [value for params in db.params for value in params.values()]


@pytest.mark.asyncio
async def test_an_account_cannot_read_keeps_each_predicates_fixed_bind(
    monkeypatch,
):
    monkeypatch.setattr(authorization, "get_permission_extension", _FixedBindName)
    db = _Recording()

    await authorization.an_account_cannot_read(
        db, [(_question(A), False), (_question(B), False)]
    )

    assert len(db.params) == 1
    bound = _bound(db)
    assert A in bound
    assert B in bound


@pytest.mark.asyncio
async def test_audiences_exceeded_keeps_each_predicates_fixed_bind(monkeypatch):
    monkeypatch.setattr(authorization, "get_permission_extension", _FixedBindName)
    db = _Recording()

    await authorization._audiences_exceeded(
        db, [(_question(A), _question(B)), (_question(C), _question(D))]
    )

    assert len(db.params) == 1
    bound = _bound(db)
    for owner in (A, B, C, D):
        assert owner in bound


@pytest.mark.asyncio
async def test_an_account_cannot_read_splits_a_batch_by_bound_parameters(
    monkeypatch,
):
    monkeypatch.setattr(authorization, "get_permission_extension", _LargeInList)
    db = _Recording()

    # 200 arms of about 300 parameters each: 60,000 in all.
    await authorization.an_account_cannot_read(
        db, [(_question(None), False) for _ in range(200)]
    )

    assert len(db.params) >= 2
    assert all(len(params) <= 30_000 for params in db.params)
    assert sum(len(params) for params in db.params) > 60_000


@pytest.mark.asyncio
async def test_audiences_exceeded_splits_a_batch_by_bound_parameters(monkeypatch):
    monkeypatch.setattr(authorization, "get_permission_extension", _LargeInList)
    db = _Recording()

    await authorization._audiences_exceeded(
        db, [(_question(None), _question(None)) for _ in range(100)]
    )

    assert len(db.params) >= 2
    assert all(len(params) <= 30_000 for params in db.params)
    assert sum(len(params) for params in db.params) > 60_000


@pytest.mark.asyncio
async def test_a_batch_still_closes_at_the_arm_limit(monkeypatch):
    monkeypatch.setattr(authorization, "get_permission_extension", _FixedBindName)
    db = _Recording()

    await authorization.an_account_cannot_read(
        db, [(_question(A), False) for _ in range(501)]
    )

    assert len(db.params) == 2


@pytest.mark.asyncio
async def test_audiences_exceeded_closes_a_batch_at_500_pairs_not_arms(
    monkeypatch,
):
    """A pair whose VRT and member share an owner adds an "o" arm to its "x"
    arm; the two count as one pair toward the statement's limit."""
    monkeypatch.setattr(authorization, "get_permission_extension", _FixedBindName)
    db = _Recording()

    await authorization._audiences_exceeded(
        db, [(_question(A), _question(A)) for _ in range(501)]
    )

    assert len(db.params) == 2


def test_bound_parameters_counts_each_value_of_an_in_list():
    from sqlalchemy import column, literal, select, tuple_

    assert authorization._bound_parameters(select(literal(1))) == 1
    assert authorization._bound_parameters(column("a").in_([1, 2, 3])) == 3
    assert (
        authorization._bound_parameters(
            tuple_(column("a"), column("b")).in_([(1, 2), (3, 4)])
        )
        == 4
    )
    assert authorization._bound_parameters(column("a").in_([])) == 0


def test_bound_parameters_counts_each_column_of_a_list_row():
    from sqlalchemy import column, tuple_

    assert (
        authorization._bound_parameters(
            tuple_(column("a"), column("b")).in_([[1, 2], [3, 4], [5, 6]])
        )
        == 6
    )


def test_own_binds_resolves_an_expanding_callable_once():
    from sqlalchemy import column

    calls = []

    def values():
        calls.append(1)
        return [1, 2, 3]

    predicate = column("a").in_(bindparam("ids", callable_=values, expanding=True))
    owned = authorization._own_binds(predicate, "p_")

    assert authorization._bound_parameters(owned) == 3
    compiled = owned.compile(
        dialect=postgresql.asyncpg.dialect(),
        compile_kwargs={"render_postcompile": True},
    )
    assert sorted(compiled.params.values()) == [1, 2, 3]
    assert len(calls) == 1


class _Scalar(_Recording):
    def scalar_one_or_none(self):
        return None


@pytest.mark.asyncio
async def test_audience_exceeds_source_keeps_each_predicates_fixed_bind(
    monkeypatch,
):
    from types import SimpleNamespace

    from app.modules.catalog.records import inherited

    monkeypatch.setattr(inherited, "get_permission_extension", _FixedBindName)
    db = _Scalar()

    def record(owner):
        return SimpleNamespace(
            id=None,
            created_by=owner,
            visibility="internal",
            record_status="published",
        )

    await inherited.audience_exceeds_source(
        db,
        record=record(A),
        dataset_id=None,
        source=inherited.InheritedSource(dataset_id=None, record=record(B)),
    )

    assert len(db.params) == 1
    bound = _bound(db)
    assert A in bound
    assert B in bound


@pytest.mark.asyncio
async def test_lost_readers_keeps_each_predicates_fixed_bind():
    from sqlalchemy import exists, select

    from app.modules.auth.models import User
    from app.modules.catalog.maps.service_public import _lost_readers

    def audience(owner):
        return RecordAudience(
            users=User.id == bindparam("owner", owner), includes_anonymous=False
        )

    lost = await _lost_readers(None, audience(A), audience(B))
    db = _Recording()
    await db.execute(select(exists().where(lost)))

    bound = _bound(db)
    assert A in bound
    assert B in bound


class _Broken(_Recording):
    """A session for which the map query finds a map and somebody is stranded."""

    info: dict = {}

    async def execute(self, statement):
        self._record(statement)
        return self

    async def scalar(self, statement):
        return True

    def first(self):
        return (None,)


class _CollidingBindNames(DefaultPermissionExtension):
    """Binds ``after_owner`` before the change and ``owner`` after it, so a
    raw ``before`` predicate would share a name with the renamed ``after``."""

    async def record_audience(self, query, user_cls, *, grant_cls=None):
        name = "after_owner" if query.visibility == "internal" else "owner"
        value = A if query.visibility == "internal" else B
        return RecordAudience(
            users=user_cls.id == bindparam(name, value), includes_anonymous=False
        )


@pytest.mark.asyncio
async def test_broken_maps_owner_admission_keeps_its_own_binds(monkeypatch):
    from app.modules.catalog.maps import service_public

    monkeypatch.setattr(service_public, "get_permission_extension", _CollidingBindNames)
    db = _Broken()

    await service_public.find_maps_broken_by_dataset_visibility(
        db,
        uuid.uuid4(),
        old_visibility="internal",
        new_visibility="private",
        record_status="published",
        record_id=uuid.uuid4(),
        owner_id=C,
    )

    final = db.params[-1]
    assert list(final.values()).count(A) == 2
    assert B in final.values()
