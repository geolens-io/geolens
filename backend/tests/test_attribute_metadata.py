"""Integration tests for attribute metadata CRUD: list, get, patch, reset.

Tests exercise the /datasets/{id}/attributes/ endpoints. Uses the same test
infrastructure as test_records_related.py (httpx AsyncClient, direct DB
insertion for setup).

Requirements:
  - Docker database must be running (docker compose up db)
  - Alembic migrations must be applied (88-01 attribute_metadata migration)
"""

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import AttributeMetadata, Dataset

from tests.factories import create_user, get_user_id
from tests.lock_wait import await_lock_wait_query


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_dataset_with_attributes(
    session: AsyncSession,
    *,
    created_by: uuid.UUID,
    name: str = "Attr Test",
    visibility: str = "public",
) -> Dataset:
    """Create a dataset with column_info so attribute metadata is auto-generated."""
    table_name = f"ds_{uuid.uuid4().hex[:12]}"

    # Create a simple data table
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} ("
            f"  gid SERIAL PRIMARY KEY,"
            f"  name TEXT,"
            f"  pop_2020 INTEGER,"
            f"  area_sqkm DOUBLE PRECISION,"
            f"  created_date DATE,"
            f"  geom GEOMETRY(Point, 4326)"
            f")"
        )
    )
    # Insert sample rows
    await session.execute(
        text(
            f"INSERT INTO data.{table_name} (name, pop_2020, area_sqkm, created_date, geom) VALUES "
            f"('City A', 100000, 45.5, '2020-01-01', ST_MakePoint(-73.9, 40.7)),"
            f"('City B', 200000, 88.2, '2021-06-15', ST_MakePoint(-118.2, 34.0)),"
            f"('City C', 50000, 12.3, '2022-03-20', ST_MakePoint(-87.6, 41.8))"
        )
    )
    await session.commit()

    column_info = [
        {"name": "name", "type": "text", "ordinal_position": 2, "is_nullable": True},
        {
            "name": "pop_2020",
            "type": "integer",
            "ordinal_position": 3,
            "is_nullable": True,
        },
        {
            "name": "area_sqkm",
            "type": "double precision",
            "ordinal_position": 4,
            "is_nullable": True,
        },
        {
            "name": "created_date",
            "type": "date",
            "ordinal_position": 5,
            "is_nullable": True,
        },
    ]

    sample_values = {
        "name": ["City A", "City B", "City C"],
        "pop_2020": [100000, 200000, 50000],
        "area_sqkm": [45.5, 88.2, 12.3],
        "created_date": ["2020-01-01", "2021-06-15", "2022-03-20"],
    }

    from app.modules.catalog.datasets.domain.service import create_dataset

    dataset = await create_dataset(
        session,
        table_name=table_name,
        title=name,
        created_by=created_by,
        column_info=column_info,
        sample_values=sample_values,
        geometry_type="POINT",
        srid=4326,
        visibility=visibility,
    )
    await session.commit()
    await session.refresh(dataset)
    return dataset


async def _set_attribute(session: AsyncSession, dataset_id, field: str, **values):
    await session.execute(
        update(AttributeMetadata)
        .where(
            AttributeMetadata.dataset_id == dataset_id,
            AttributeMetadata.field_name == field,
        )
        .values(**values)
    )


class TestColumnMeaningsOnTheDataset:
    """GET /datasets/{id} says what each column means, beside its type."""

    async def test_columns_carry_their_labels_units_and_description(
        self, client: AsyncClient, test_db_session: AsyncSession
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        await _set_attribute(
            test_db_session,
            ds.id,
            "pop_2020",
            title="Land use",
            description="How the parcel is used.",
            units="code",
            value_labels={"210": "One family home", "311": "Vacant land"},
        )
        await test_db_session.commit()

        resp = await client.get(f"/datasets/{ds.id}")

        assert resp.status_code == 200, resp.text
        columns = {c["name"]: c for c in resp.json()["column_info"]}
        assert list(columns) == ["name", "pop_2020", "area_sqkm", "created_date"]
        meaning = ("title", "description", "units", "value_labels", "value_label_count")
        assert {k: columns["pop_2020"][k] for k in meaning} == {
            "title": "Land use",
            "description": "How the parcel is used.",
            "units": "code",
            "value_labels": {"210": "One family home", "311": "Vacant land"},
            "value_label_count": 2,
        }
        assert columns["pop_2020"]["type"] == "integer"
        assert columns["name"]["value_labels"] is None
        assert columns["name"]["value_label_count"] is None

    async def test_columns_carry_the_role_the_attributes_route_shows(
        self, client: AsyncClient, test_db_session: AsyncSession
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        await _set_attribute(
            test_db_session, ds.id, "pop_2020", semantic_role="categorical"
        )
        await test_db_session.commit()

        detail = (await client.get(f"/datasets/{ds.id}")).json()
        listed = (await client.get(f"/datasets/{ds.id}/attributes/")).json()

        roles = {a["field_name"]: a["semantic_role"] for a in listed["attributes"]}
        shown = {c["name"]: c["semantic_role"] for c in detail["column_info"]}
        assert shown["pop_2020"] == "categorical"
        assert shown == {name: roles[name] for name in shown}
        assert None not in shown.values()

    async def test_labels_too_large_to_inline_leave_their_count(
        self, client: AsyncClient, test_db_session: AsyncSession
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        large = {str(i): "x" * 400 for i in range(100)}
        await _set_attribute(test_db_session, ds.id, "name", value_labels=large)
        await _set_attribute(
            test_db_session, ds.id, "area_sqkm", value_labels={"1": "Small"}
        )
        await test_db_session.commit()

        columns = {
            c["name"]: c
            for c in (await client.get(f"/datasets/{ds.id}")).json()["column_info"]
        }

        assert columns["name"]["value_labels"] is None
        assert columns["name"]["value_label_count"] == 100
        assert columns["area_sqkm"]["value_labels"] == {"1": "Small"}

    async def test_labels_on_an_unlisted_column_use_none_of_the_limit(
        self, client: AsyncClient, test_db_session: AsyncSession
    ):
        """The geometry has an attribute but is not one of the columns."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        labels = {str(i): "x" * 400 for i in range(60)}
        await _set_attribute(test_db_session, ds.id, "name", value_labels=labels)
        await _set_attribute(
            test_db_session,
            ds.id,
            "geom",
            value_labels={str(i): "x" * 400 for i in range(30)},
        )
        await test_db_session.commit()

        columns = (await client.get(f"/datasets/{ds.id}")).json()["column_info"]

        assert next(c for c in columns if c["name"] == "name")["value_labels"] == labels


# ---------------------------------------------------------------------------
# Auto-population tests
# ---------------------------------------------------------------------------


class TestAttributeAutoPopulation:
    async def test_auto_populated_after_create(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Create dataset with column_info, verify attributes are auto-generated."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        assert resp.status_code == 200
        data = resp.json()
        # 4 columns + 1 geometry = 5
        assert data["total"] == 5
        field_names = {a["field_name"] for a in data["attributes"]}
        assert "name" in field_names
        assert "pop_2020" in field_names
        assert "area_sqkm" in field_names
        assert "created_date" in field_names
        assert "geom" in field_names

    async def test_geometry_column_included(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify geom row exists with correct semantic_role and domain_type."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs = resp.json()["attributes"]
        geom = next(a for a in attrs if a["field_name"] == "geom")
        assert geom["semantic_role"] == "geometry"
        assert geom["domain_type"] == "geometry"

    async def test_semantic_role_inference(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify semantic roles inferred correctly for different column types."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["pop_2020"]["semantic_role"] == "measure"
        assert attrs_by_name["name"]["semantic_role"] == "label"
        assert attrs_by_name["created_date"]["semantic_role"] == "temporal"

    async def test_domain_type_inference(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify domain types inferred correctly from PostgreSQL data types."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["pop_2020"]["domain_type"] == "discrete"
        assert attrs_by_name["area_sqkm"]["domain_type"] == "continuous"
        assert attrs_by_name["created_date"]["domain_type"] == "temporal"
        assert attrs_by_name["name"]["domain_type"] == "text"

    async def test_unit_suffix_inference(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify area_sqkm gets units='square kilometers' from suffix."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["area_sqkm"]["units"] == "square kilometers"

    async def test_title_humanization(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify column names are humanized into titles."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["pop_2020"]["title"] == "Pop 2020"
        assert attrs_by_name["area_sqkm"]["title"] == "Area Sqkm"
        assert attrs_by_name["created_date"]["title"] == "Created Date"

    async def test_example_values_populated(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify non-geometry columns have example_values populated."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["name"]["example_values"] is not None
        assert isinstance(attrs_by_name["name"]["example_values"], list)
        assert len(attrs_by_name["name"]["example_values"]) > 0

    async def test_geometry_example_values_null(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify geom row has example_values=None."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["geom"]["example_values"] is None

    async def test_ordinal_position_populated(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Verify ordinal_position is set from column_info."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attrs_by_name = {a["field_name"]: a for a in resp.json()["attributes"]}
        assert attrs_by_name["name"]["ordinal_position"] == 2
        assert attrs_by_name["pop_2020"]["ordinal_position"] == 3
        assert attrs_by_name["area_sqkm"]["ordinal_position"] == 4
        assert attrs_by_name["created_date"]["ordinal_position"] == 5


# ---------------------------------------------------------------------------
# API CRUD tests
# ---------------------------------------------------------------------------


class TestAttributeAPI:
    async def test_list_attributes(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """GET /datasets/{id}/attributes/ returns correct total and all fields."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 5
        # Verify response shape
        attr = data["attributes"][0]
        assert "id" in attr
        assert "dataset_id" in attr
        assert "field_name" in attr
        assert "user_modified_fields" in attr

    async def test_get_single_attribute(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """GET /datasets/{id}/attributes/{attr_id}/ returns the correct attribute."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/{attr['id']}/", headers=admin_auth_header
        )
        assert resp.status_code == 200
        assert resp.json()["id"] == attr["id"]
        assert resp.json()["field_name"] == attr["field_name"]

    async def test_get_attribute_not_found(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """GET with fake attr_id returns 404."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        fake_id = str(uuid.uuid4())
        resp = await client.get(
            f"/datasets/{ds.id}/attributes/{fake_id}/", headers=admin_auth_header
        )
        assert resp.status_code == 404

    async def test_patch_sets_user_modified_fields(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """PATCH with title adds 'title' to user_modified_fields."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "name"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"title": "Custom Name"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["title"] == "Custom Name"
        assert "title" in data["user_modified_fields"]

    async def test_patch_attribute_description(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """PATCH with description works."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "pop_2020"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"description": "Total population in 2020"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["description"] == "Total population in 2020"
        assert "description" in resp.json()["user_modified_fields"]

    async def test_patch_attribute_units(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """PATCH with units works."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "pop_2020"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "people"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["units"] == "people"

    async def test_reset_attribute(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """After PATCH + POST reset, user_modified_fields is empty and title reverts."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "pop_2020"
        )
        original_title = attr["title"]

        # PATCH to change title and add description
        await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"title": "Population", "description": "Total population"},
            headers=admin_auth_header,
        )

        # Reset
        reset_resp = await client.post(
            f"/datasets/{ds.id}/attributes/{attr['id']}/reset/",
            headers=admin_auth_header,
        )
        assert reset_resp.status_code == 200
        data = reset_resp.json()
        assert data["user_modified_fields"] == []
        assert data["title"] == original_title
        assert data["description"] is None

    async def test_list_requires_auth(
        self,
        client: AsyncClient,
        test_db_session: AsyncSession,
    ):
        """GET without token on public dataset returns 200 (anonymous allowed)."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        resp = await client.get(f"/datasets/{ds.id}/attributes/")
        assert resp.status_code == 200

    async def test_patch_requires_editor(
        self,
        client: AsyncClient,
        viewer_auth_header: dict,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """PATCH with viewer token returns 403."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"title": "Should Fail"},
            headers=viewer_auth_header,
        )
        assert resp.status_code == 403

    async def test_reset_requires_editor(
        self,
        client: AsyncClient,
        viewer_auth_header: dict,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """POST reset with viewer token returns 403."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]
        resp = await client.post(
            f"/datasets/{ds.id}/attributes/{attr['id']}/reset/",
            headers=viewer_auth_header,
        )
        assert resp.status_code == 403

    async def test_attribute_not_found_dataset(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
    ):
        """GET attributes for nonexistent dataset returns 404."""
        fake_id = str(uuid.uuid4())
        resp = await client.get(
            f"/datasets/{fake_id}/attributes/", headers=admin_auth_header
        )
        assert resp.status_code == 404

    async def test_patch_checks_dataset_access(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Editor on private dataset they don't own gets 404."""
        # Create editor user
        from tests.conftest import _create_test_user

        editor_header, editor_user_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )

        # Create private dataset owned by admin
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(
            test_db_session, created_by=admin_id, visibility="private"
        )

        # Get attribute ID (via admin)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]

        # Editor tries to patch - should get 404 (access denied)
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"title": "Should Fail"},
            headers=editor_header,
        )
        assert resp.status_code == 404

    async def test_reset_checks_dataset_access(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Editor on private dataset they don't own cannot reset."""
        from tests.conftest import _create_test_user

        editor_header, _ = await _create_test_user(client, admin_auth_header, "editor")

        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(
            test_db_session, created_by=admin_id, visibility="private"
        )

        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]

        resp = await client.post(
            f"/datasets/{ds.id}/attributes/{attr['id']}/reset/",
            headers=editor_header,
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Null and validation tests
# ---------------------------------------------------------------------------


class TestTimestampUnits:
    """Epoch units mark an integer, temporal column; other units stay free text."""

    async def _attr(self, client, headers, session, field):
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        listed = await client.get(f"/datasets/{ds.id}/attributes/", headers=headers)
        attr = next(a for a in listed.json()["attributes"] if a["field_name"] == field)
        return ds, attr

    async def test_integer_temporal_column_accepts_epoch_units(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        ds, attr = await self._attr(
            client, admin_auth_header, test_db_session, "pop_2020"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "epoch_milliseconds", "semantic_role": "temporal"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["units"] == "epoch_milliseconds"

    async def test_epoch_units_refused_without_temporal_role(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        ds, attr = await self._attr(
            client, admin_auth_header, test_db_session, "pop_2020"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "epoch_seconds"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422

    async def test_epoch_units_checked_against_the_role_seen_under_the_lock(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        monkeypatch,
    ):
        ds, attr = await self._attr(
            client, admin_auth_header, test_db_session, "pop_2020"
        )
        first = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"semantic_role": "temporal"},
            headers=admin_auth_header,
        )
        assert first.status_code == 200

        from app.modules.catalog.features import service as features_service

        real_lock = features_service.lock_catalog_rows_for_write

        async def lock_then_change_role(db, dataset):
            await real_lock(db, dataset)
            await db.execute(
                update(AttributeMetadata)
                .where(AttributeMetadata.id == uuid.UUID(attr["id"]))
                .values(semantic_role="measure")
                .execution_options(synchronize_session=False)
            )

        monkeypatch.setattr(
            features_service, "lock_catalog_rows_for_write", lock_then_change_role
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "epoch_seconds"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422

    async def test_epoch_units_refused_on_a_non_integer_column(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        ds, attr = await self._attr(
            client, admin_auth_header, test_db_session, "area_sqkm"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "epoch_seconds", "semantic_role": "temporal"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422

    async def test_free_text_units_still_accepted(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        ds, attr = await self._attr(
            client, admin_auth_header, test_db_session, "area_sqkm"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"units": "square kilometres"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200


class TestAttributeNullAndValidation:
    async def test_patch_clear_field_to_null(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Send {"title": null}, verify title is None in response."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "name"
        )
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"title": None},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["title"] is None

    async def test_patch_omitted_field_unchanged(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Send {"description": "x"}, verify title is unchanged."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = next(
            a for a in list_resp.json()["attributes"] if a["field_name"] == "name"
        )
        original_title = attr["title"]
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"description": "A description"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["title"] == original_title
        assert resp.json()["description"] == "A description"

    async def test_patch_invalid_semantic_role_422(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Send bad semantic_role value, expect 422."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"semantic_role": "invalid_role"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422

    async def test_patch_invalid_domain_type_422(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Send bad domain_type value, expect 422."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)
        list_resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        attr = list_resp.json()["attributes"][0]
        resp = await client.patch(
            f"/datasets/{ds.id}/attributes/{attr['id']}/",
            json={"domain_type": "nonexistent_type"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# is_current flag tests
# ---------------------------------------------------------------------------


class TestAttributeVersion:
    async def test_tenant_reader_needs_no_catalog_grants_for_attribute_versions(
        self, test_db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        import app.core.db as db_module
        from app.core.db.tenant_schema import tenant_reader_role
        from app.core.db.tenant_session import (
            install_tenant_session_hook,
            tenant_job_context,
        )
        from app.modules.auth.models import User
        from app.modules.catalog.datasets.api.router_metadata import (
            list_attributes_endpoint,
            reset_attribute_endpoint,
            update_attribute_endpoint,
        )
        from app.modules.catalog.datasets.domain.schemas import AttributeMetadataUpdate

        session = test_db_session
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        tenant = "00000000-0000-0000-0000-000000000001"
        table = f"data_t_{tenant.replace('-', '_')}.{ds.table_name}"
        ds.tenant_id = uuid.UUID(tenant)
        await session.execute(
            text(f"CREATE TABLE {table} AS SELECT 'Tenant sample'::text AS name")
        )
        await session.commit()
        install_tenant_session_hook(db_module.engine)
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
                with tenant_job_context(tenant):
                    role, catalog = (
                        await session.execute(
                            text(
                                f"SELECT current_user, has_schema_privilege('catalog', 'USAGE') FROM {table}"
                            )
                        )
                    ).one()
                    assert role == tenant_reader_role(tenant)
                    assert not catalog
                    user = await session.get(User, admin_id)
                    listed = await list_attributes_endpoint(
                        ds.id, include_removed=False, user=user, db=session
                    )
                    field = next(a for a in listed.attributes if a.field_name == "name")
                    assert field.attribute_version
                    saved = await update_attribute_endpoint(
                        ds.id,
                        field.id,
                        AttributeMetadataUpdate(description="Edited"),
                        expected_attribute_version=field.attribute_version,
                        user=user,
                        db=session,
                    )
                    assert saved.description == "Edited"
                    assert saved.attribute_version != field.attribute_version
                    reset = await reset_attribute_endpoint(
                        ds.id,
                        field.id,
                        expected_attribute_version=saved.attribute_version,
                        user=user,
                        db=session,
                    )
                    assert reset.description is None
                    assert reset.example_values == ["Tenant sample"]
        finally:
            await session.rollback()
            await session.execute(text(f"DROP TABLE {table}"))
            await session.commit()

    @pytest.mark.parametrize("action", ["patch", "reset"])
    async def test_losing_admin_while_waiting_on_the_attribute_refuses_the_write(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        action: str,
    ):
        from tests.write_recheck_races import _move_to_role, delete_users

        session = test_db_session
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        await _set_attribute(
            session,
            ds.id,
            "name",
            description="Confirmed",
            user_modified_fields=["description"],
        )
        await session.commit()
        listed = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "name"
        )
        path = f"/datasets/{ds.id}/attributes/{before['id']}/"
        headers, writer = await create_user(client, admin_auth_header, "admin")
        writer_id = uuid.UUID(writer)
        try:
            await session.execute(
                select(AttributeMetadata.id)
                .where(AttributeMetadata.id == uuid.UUID(before["id"]))
                .with_for_update()
            )
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            async with asyncio.TaskGroup() as tasks:
                waiting = tasks.create_task(
                    client.post(f"{path}reset/", headers=headers)
                    if action == "reset"
                    else client.patch(
                        path, json={"description": "Late"}, headers=headers
                    )
                )
                await await_lock_wait_query(blocked_by=pid)
                await session.execute(_move_to_role(writer_id, "editor"))
                await session.commit()

            assert waiting.result().status_code == 403
            assert (await client.get(path, headers=admin_auth_header)).json() == before
            audit = select(AuditLog.id).where(
                AuditLog.resource_id == ds.id,
                AuditLog.action.in_(["attribute.edit", "attribute.reset"]),
            )
            assert await session.scalar(audit) is None
        finally:
            await delete_users(writer_id)

    @pytest.mark.parametrize("action", ["patch", "reset"])
    async def test_conditional_write_returns_the_version_before_a_concurrent_rebuild(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        action: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        from app.modules.catalog.datasets.api import router_metadata

        session = test_db_session
        headers = admin_auth_header
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        # Reset skips sampling a geometry field, so no sample holds the table.
        await _set_attribute(
            session, ds.id, "geom", data_type="geometry", description="Original"
        )
        await session.commit()
        listed = await client.get(f"/datasets/{ds.id}/attributes/", headers=headers)
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "geom"
        )
        path = f"/datasets/{ds.id}/attributes/{before['id']}/"
        params = {"expected_attribute_version": before["attribute_version"]}

        async def rebuild():
            await session.execute(
                text(f"ALTER TABLE data.{ds.table_name} RENAME TO {ds.table_name}_old")
            )
            await session.execute(
                text(
                    f"CREATE TABLE data.{ds.table_name} (LIKE data.{ds.table_name}_old)"
                )
            )
            await session.commit()

        emit = router_metadata.audit_emit

        async def rebuild_before_commit(db, audit):
            await emit(db, audit)
            pid = await db.scalar(text("SELECT pg_backend_pid()"))
            replacing = tasks.create_task(rebuild())
            blocked = tasks.create_task(await_lock_wait_query(blocked_by=pid))
            await asyncio.wait(
                (replacing, blocked), return_when=asyncio.FIRST_COMPLETED
            )
            if replacing.done():
                blocked.cancel()

        monkeypatch.setattr(router_metadata, "audit_emit", rebuild_before_commit)
        async with asyncio.TaskGroup() as tasks:
            saved = (
                await client.post(f"{path}reset/", params=params, headers=headers)
                if action == "reset"
                else await client.patch(
                    path, json={"description": "Edited"}, params=params, headers=headers
                )
            )
        assert saved.status_code == 200
        assert saved.json()["description"] == (None if action == "reset" else "Edited")
        current = (await client.get(path, headers=headers)).json()
        assert current["attribute_version"] != saved.json()["attribute_version"]
        assert current == {
            **saved.json(),
            "attribute_version": current["attribute_version"],
        }
        stale = await client.patch(
            path,
            json={"description": "Late"},
            params={"expected_attribute_version": saved.json()["attribute_version"]},
            headers=headers,
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "attribute_changed"

    @pytest.mark.parametrize("action", ["patch", "empty", "reset"])
    async def test_checks_for_competing_edits_after_the_catalog_wait(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        action: str,
    ):
        session = test_db_session
        headers = admin_auth_header
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        url = f"/datasets/{ds.id}/attributes/"
        listed = await client.get(url, headers=headers)
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "name"
        )
        path = f"{url}{before['id']}/"
        assert (await client.get(path, headers=headers)).json() == before
        version = before["attribute_version"]
        assert version
        params = {"expected_attribute_version": version}
        await session.execute(
            select(Dataset.id).where(Dataset.id == ds.id).with_for_update()
        )
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        async with asyncio.TaskGroup() as tasks:
            waiting = tasks.create_task(
                client.post(f"{path}reset/", params=params, headers=headers)
                if action == "reset"
                else client.patch(
                    path,
                    json={} if action == "empty" else {"description": "Late"},
                    params=params,
                    headers=headers,
                )
            )
            await await_lock_wait_query(blocked_by=pid)
            await _set_attribute(
                session,
                ds.id,
                "name",
                description="Confirmed",
                user_modified_fields=["description"],
            )
            await session.commit()

        assert waiting.result().status_code == 409
        assert waiting.result().json()["detail"]["code"] == "attribute_changed"
        current = (await client.get(path, headers=headers)).json()
        assert current["description"] == "Confirmed"
        assert current["user_modified_fields"] == ["description"]
        assert current["attribute_version"] != version
        audit = select(AuditLog.id).where(
            AuditLog.resource_id == ds.id,
            AuditLog.action.in_(["attribute.edit", "attribute.reset"]),
        )
        assert await session.scalar(audit) is None

    async def test_same_name_and_type_on_a_rebuilt_table_require_a_fresh_version(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        session = test_db_session
        headers = admin_auth_header
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        url = f"/datasets/{ds.id}/attributes/"
        listed = await client.get(url, headers=headers)
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "name"
        )
        path = f"{url}{before['id']}/"

        # A registered relation can be rebuilt between catalog refreshes.
        await session.execute(
            text(f"ALTER TABLE data.{ds.table_name} RENAME TO {ds.table_name}_old")
        )
        await session.execute(
            text(f"CREATE TABLE data.{ds.table_name} (LIKE data.{ds.table_name}_old)")
        )
        await session.commit()
        stale = await client.patch(
            path,
            json={"title": "Late"},
            params={"expected_attribute_version": before["attribute_version"]},
            headers=headers,
        )
        assert stale.status_code == 409
        current = (await client.get(path, headers=headers)).json()
        assert current["title"] == before["title"]
        assert current["attribute_version"] != before["attribute_version"]

    async def test_an_empty_edit_without_a_version_waits_for_no_lock(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        session = test_db_session
        headers = admin_auth_header
        ds = await _create_dataset_with_attributes(
            session, created_by=await get_user_id(session, "admin")
        )
        await session.commit()
        listed = await client.get(f"/datasets/{ds.id}/attributes/", headers=headers)
        before = listed.json()["attributes"][0]
        await session.execute(
            text("SELECT 1 FROM catalog.datasets WHERE id = :id FOR UPDATE"),
            {"id": ds.id},
        )

        response = await client.patch(
            f"/datasets/{ds.id}/attributes/{before['id']}/", json={}, headers=headers
        )

        assert response.status_code == 200
        assert response.json() == before

    async def test_an_empty_edit_never_pairs_old_values_with_a_newer_version(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        monkeypatch,
    ):
        from app.modules.catalog.datasets.api import router_metadata

        session = test_db_session
        headers = admin_auth_header
        ds = await _create_dataset_with_attributes(
            session, created_by=await get_user_id(session, "admin")
        )
        await session.commit()
        read_versions = router_metadata.attribute_versions

        async def after_a_competing_edit(*args):
            await _set_attribute(session, ds.id, "name", title="Confirmed")
            await session.commit()
            return await read_versions(*args)

        listed = await client.get(f"/datasets/{ds.id}/attributes/", headers=headers)
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "name"
        )
        path = f"/datasets/{ds.id}/attributes/{before['id']}/"
        with monkeypatch.context() as patched:
            patched.setattr(
                router_metadata, "attribute_versions", after_a_competing_edit
            )
            response = await client.patch(path, json={}, headers=headers)

        assert response.status_code == 200
        assert response.json() == (await client.get(path, headers=headers)).json()
        assert response.json()["title"] == "Confirmed"

    async def test_list_batches_versions_for_fields_without_a_physical_column(
        self, test_db_session: AsyncSession
    ):
        from app.modules.catalog.datasets.api.router_metadata import (
            list_attributes_endpoint,
        )

        session = test_db_session
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        conn = (await session.connection()).sync_connection
        count = 0

        def tick(*args):
            nonlocal count
            count += 1

        async def measure():
            nonlocal count
            count = 0
            event.listen(conn, "before_cursor_execute", tick)
            try:
                result = await list_attributes_endpoint(
                    ds.id, include_removed=False, user=None, db=session
                )
            finally:
                event.remove(conn, "before_cursor_execute", tick)
            return result.attributes, count

        small, base_count = await measure()
        session.add_all(
            AttributeMetadata(dataset_id=ds.id, field_name=f"extra_{i}")
            for i in range(40)
        )
        await session.flush()
        wide, wide_count = await measure()
        assert len(wide) == len(small) + 40
        assert wide_count == base_count
        assert all(a.attribute_version for a in wide)
        assert len({a.attribute_version for a in wide}) == len(wide)


class TestAttributeCurrentFlag:
    @pytest.mark.parametrize("versioned", [True, False])
    @pytest.mark.parametrize("action", ["patch", "reset"])
    async def test_drop_while_waiting_refuses_only_a_versioned_edit(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
        action: str,
        versioned: bool,
    ):
        from app.modules.catalog.layers.service import drop_column

        session = test_db_session
        headers = admin_auth_header
        admin_id = await get_user_id(session, "admin")
        ds = await _create_dataset_with_attributes(session, created_by=admin_id)
        await _set_attribute(
            session,
            ds.id,
            "name",
            description="City name",
            user_modified_fields=["description"],
        )
        await session.commit()
        url = f"/datasets/{ds.id}/attributes/"
        listed = await client.get(url, headers=headers)
        before = next(
            a for a in listed.json()["attributes"] if a["field_name"] == "name"
        )
        path = f"{url}{before['id']}/"
        params = (
            {"expected_attribute_version": before["attribute_version"]}
            if versioned
            else {}
        )

        # PATCH waits on the catalog rows. Reset first waits to sample the table.
        await drop_column(session, ds, "name")
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        async with asyncio.TaskGroup() as tasks:
            waiting = tasks.create_task(
                client.patch(
                    path, json={"description": "Late"}, params=params, headers=headers
                )
                if action == "patch"
                else client.post(f"{path}reset/", params=params, headers=headers)
            )
            await await_lock_wait_query(blocked_by=pid)
            await session.commit()

        if not versioned:
            assert waiting.result().status_code == 200
            assert waiting.result().json()["is_current"] is False
            return
        assert waiting.result().status_code == 404
        retained = await client.get(path, headers=headers)
        assert retained.json() == {
            **before,
            "is_current": False,
            "attribute_version": None,
        }
        audit = select(AuditLog.id).where(
            AuditLog.resource_id == ds.id,
            AuditLog.action.in_(["attribute.edit", "attribute.reset"]),
        )
        assert await session.scalar(audit) is None

    async def test_list_excludes_removed_by_default(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Rows with is_current=false are excluded from default list."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)

        # Mark one attribute as removed
        result = await test_db_session.execute(
            select(AttributeMetadata).where(
                AttributeMetadata.dataset_id == ds.id,
                AttributeMetadata.field_name == "name",
            )
        )
        attr = result.scalar_one()
        attr.is_current = False
        await test_db_session.commit()

        resp = await client.get(
            f"/datasets/{ds.id}/attributes/", headers=admin_auth_header
        )
        assert resp.status_code == 200
        field_names = {a["field_name"] for a in resp.json()["attributes"]}
        assert "name" not in field_names
        assert resp.json()["total"] == 4

    async def test_list_include_removed_param(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """include_removed=true returns all rows including removed."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)

        # Mark one attribute as removed
        result = await test_db_session.execute(
            select(AttributeMetadata).where(
                AttributeMetadata.dataset_id == ds.id,
                AttributeMetadata.field_name == "name",
            )
        )
        attr = result.scalar_one()
        attr.is_current = False
        await test_db_session.commit()

        resp = await client.get(
            f"/datasets/{ds.id}/attributes/?include_removed=true",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        field_names = {a["field_name"] for a in resp.json()["attributes"]}
        assert "name" in field_names
        assert resp.json()["total"] == 5

    async def test_reupload_marks_removed_columns(
        self,
        test_db_session: AsyncSession,
    ):
        """Remove column from refresh, verify is_current=false."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)

        # Simulate re-upload with a subset of columns (name column removed)
        from app.processing.ingest.metadata import refresh_attribute_metadata

        new_column_info = [
            {
                "name": "pop_2020",
                "type": "integer",
                "ordinal_position": 2,
                "is_nullable": True,
            },
            {
                "name": "area_sqkm",
                "type": "double precision",
                "ordinal_position": 3,
                "is_nullable": True,
            },
            {
                "name": "created_date",
                "type": "date",
                "ordinal_position": 4,
                "is_nullable": True,
            },
        ]
        await refresh_attribute_metadata(
            test_db_session,
            ds.id,
            new_column_info,
            geometry_type="POINT",
        )
        await test_db_session.commit()

        # Check that "name" is now is_current=false
        result = await test_db_session.execute(
            select(AttributeMetadata).where(
                AttributeMetadata.dataset_id == ds.id,
                AttributeMetadata.field_name == "name",
            )
        )
        attr = result.scalar_one()
        assert attr.is_current is False


# ---------------------------------------------------------------------------
# Cascade delete tests
# ---------------------------------------------------------------------------


class TestAttributeCascadeDelete:
    async def test_delete_dataset_cascades_attributes(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session: AsyncSession,
    ):
        """Delete dataset, verify no attribute_metadata rows remain."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(
            test_db_session, created_by=admin_id, name="Cascade Attr Test"
        )
        dataset_id = ds.id

        # Verify attributes exist
        result = await test_db_session.execute(
            select(AttributeMetadata).where(AttributeMetadata.dataset_id == dataset_id)
        )
        assert len(result.all()) > 0

        # Delete the dataset
        await client.request(
            "DELETE",
            f"/datasets/{dataset_id}",
            json={"confirm_title": "Cascade Attr Test"},
            headers=admin_auth_header,
        )

        # Verify attributes are gone
        result = await test_db_session.execute(
            select(AttributeMetadata).where(AttributeMetadata.dataset_id == dataset_id)
        )
        assert len(result.all()) == 0


# ---------------------------------------------------------------------------
# Unique constraint tests
# ---------------------------------------------------------------------------


class TestAttributeUniqueConstraint:
    async def test_unique_dataset_field_name(
        self,
        test_db_session: AsyncSession,
    ):
        """Verify unique constraint prevents duplicate (dataset_id, field_name)."""
        from sqlalchemy.exc import IntegrityError

        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset_with_attributes(test_db_session, created_by=admin_id)

        # Try to insert a duplicate field_name for same dataset
        duplicate = AttributeMetadata(
            dataset_id=ds.id,
            field_name="name",  # already exists
            title="Duplicate",
            is_current=True,
        )
        test_db_session.add(duplicate)
        with pytest.raises(IntegrityError):
            await test_db_session.flush()
        await test_db_session.rollback()
