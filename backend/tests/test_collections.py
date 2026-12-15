"""Integration tests for collection CRUD, membership, and visibility endpoints.

Tests cover: create/edit/delete collections (auth and validation),
add/remove datasets (multi-membership), aggregated extent computation,
RBAC on member dataset listings, and audit logging.

Requirements:
  - Docker database must be running (docker compose up db)
  - Alembic migrations must be applied
"""

import uuid

import pytest
from datetime import UTC, date, datetime

from httpx import AsyncClient

from app.modules.catalog.datasets.domain.models import Dataset

from tests.conftest import _create_test_user
from tests.factories import create_dataset, get_user_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_dataset(
    session,
    *,
    created_by: uuid.UUID,
    name: str = "Test Dataset",
    visibility: str = "public",
    extent_wkt: str | None = None,
    data_vintage_start: date | None = None,
    data_vintage_end: date | None = None,
) -> Dataset:
    """Insert a Record + Dataset pair directly into the DB."""
    return await create_dataset(
        session,
        created_by=created_by,
        name=name,
        description=f"Test dataset: {name}",
        visibility=visibility,
        feature_count=100,
        temporal_start=data_vintage_start,
        temporal_end=data_vintage_end,
        spatial_extent_wkt=extent_wkt,
    )


# ---------------------------------------------------------------------------
# SC1: Create collection
# ---------------------------------------------------------------------------


class TestCreateCollection:
    async def test_create_collection_as_admin(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """POST /catalog/collections as admin returns 201 with correct fields."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": "Admin Collection", "description": "Created by admin"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Admin Collection"
        assert data["description"] == "Created by admin"
        assert data["dataset_count"] == 0
        assert data["extent_bbox"] is None
        assert "id" in data

    async def test_create_collection_invalidates_admin_list_cache(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """Regression: create must bust the 60s admin list cache.

        The list endpoint caches admin views under
        ``catalog:collections:admin:{skip}:{limit}``. Before the fix, create
        (unlike update/delete) did not call invalidate_catalog_cache(), so a
        freshly created collection stayed hidden behind the stale cache — the
        201 + success toast were real, but it never appeared in the list.
        """
        # Populate the admin list cache (default skip=0, limit=50).
        first = await client.get("/catalog/collections/", headers=admin_auth_header)
        assert first.status_code == 200
        assert "Cache Bust Collection" not in {
            c["name"] for c in first.json()["collections"]
        }

        created = await client.post(
            "/catalog/collections/",
            json={"name": "Cache Bust Collection"},
            headers=admin_auth_header,
        )
        assert created.status_code == 201

        # The very next list must reflect it — proving the cache was busted.
        second = await client.get("/catalog/collections/", headers=admin_auth_header)
        assert second.status_code == 200
        assert "Cache Bust Collection" in {
            c["name"] for c in second.json()["collections"]
        }

    async def test_create_collection_as_editor(
        self, client: AsyncClient, editor_auth_header: dict
    ):
        """POST /catalog/collections as editor returns 201."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Editor Collection {uuid.uuid4().hex[:6]}"},
            headers=editor_auth_header,
        )
        assert resp.status_code == 201

    async def test_create_collection_as_viewer_forbidden(
        self, client: AsyncClient, viewer_auth_header: dict
    ):
        """POST /catalog/collections as viewer returns 403."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": "Should Fail"},
            headers=viewer_auth_header,
        )
        assert resp.status_code == 403

    async def test_create_collection_unauthenticated(self, client: AsyncClient):
        """POST /catalog/collections without auth returns 401."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": "No Auth"},
        )
        assert resp.status_code == 401

    async def test_create_collection_duplicate_name(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """Creating two collections with the same name returns 409."""
        unique_name = f"Duplicate Test {uuid.uuid4().hex[:6]}"
        resp1 = await client.post(
            "/catalog/collections/",
            json={"name": unique_name},
            headers=admin_auth_header,
        )
        assert resp1.status_code == 201

        resp2 = await client.post(
            "/catalog/collections/",
            json={"name": unique_name},
            headers=admin_auth_header,
        )
        assert resp2.status_code == 409


# ---------------------------------------------------------------------------
# SC2: Edit and delete
# ---------------------------------------------------------------------------


class TestUpdateDeleteCollection:
    async def test_update_collection(
        self, client: AsyncClient, editor_auth_header: dict
    ):
        """PATCH /catalog/collections/{id} updates name."""
        # Create
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Update Me {uuid.uuid4().hex[:6]}"},
            headers=editor_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        # Update
        resp = await client.patch(
            f"/catalog/collections/{coll_id}",
            json={"name": "Updated Name"},
            headers=editor_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "Updated Name"

    async def test_delete_collection_as_admin(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """DELETE /catalog/collections/{id} as admin returns 204."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Delete Me {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        resp = await client.delete(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 204

        # Verify gone
        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 404

    async def test_delete_collection_as_non_owner_editor_forbidden(
        self, client: AsyncClient, admin_auth_header: dict, editor_auth_header: dict
    ):
        """A non-owner editor cannot delete a collection they did not create (403).

        Only the collection's creator or a global admin may delete it; the
        manage_collections capability alone is not ownership.
        """
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Editor Delete {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        # Non-owner editor is forbidden.
        resp = await client.delete(
            f"/catalog/collections/{coll_id}",
            headers=editor_auth_header,
        )
        assert resp.status_code == 403

        # The admin owner can still delete it.
        resp = await client.delete(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 204

    async def test_delete_collection_as_owner_editor_allowed(
        self, client: AsyncClient, editor_auth_header: dict
    ):
        """An editor may delete a collection they created (owner)."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"My Own {uuid.uuid4().hex[:6]}"},
            headers=editor_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        resp = await client.delete(
            f"/catalog/collections/{coll_id}",
            headers=editor_auth_header,
        )
        assert resp.status_code == 204

    async def test_update_collection_as_non_owner_editor_forbidden(
        self, client: AsyncClient, admin_auth_header: dict, editor_auth_header: dict
    ):
        """A non-owner editor cannot rename a collection they did not create (403)."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Admin Owned {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        resp = await client.patch(
            f"/catalog/collections/{coll_id}",
            json={"name": "Hijacked"},
            headers=editor_auth_header,
        )
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# SC3: Multi-membership
# ---------------------------------------------------------------------------


class TestCollectionMembership:
    async def test_add_datasets_to_collection(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """POST datasets to collection adds them; GET lists them."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds1 = await _create_dataset(
            test_db_session, created_by=admin_id, name="Coll DS 1"
        )
        ds2 = await _create_dataset(
            test_db_session, created_by=admin_id, name="Coll DS 2"
        )

        # Create collection
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Membership Test {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        # Add datasets
        resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds1.id), str(ds2.id)]},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        assert resp.json()["added"] == 2

        # List datasets in collection
        resp = await client.get(
            f"/catalog/collections/{coll_id}/datasets/",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        ds_ids = {d["id"] for d in data["datasets"]}
        assert str(ds1.id) in ds_ids
        assert str(ds2.id) in ds_ids

    async def test_add_unauthorized_private_dataset_rejected(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Editor cannot link ANOTHER user's PRIVATE dataset.

        manage_collections gates the action but not the link target. Without the
        write-time per-dataset re-auth (mirroring the FK-relationship / VRT
        SEC-C pattern) an editor could attach a private dataset they cannot read.
        check_dataset_access raises 404 for the unauthorized link target.
        """
        owner_headers, owner_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        attacker_headers, _ = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        private = await _create_dataset(
            test_db_session,
            created_by=uuid.UUID(owner_id),
            name="Owner private DS",
            visibility="private",
        )

        # Attacker (editor B) creates their own collection
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Attacker Coll {uuid.uuid4().hex[:6]}"},
            headers=attacker_headers,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        # Attempt to link editor A's private dataset → denied
        resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(private.id)]},
            headers=attacker_headers,
        )
        assert resp.status_code in (403, 404), (
            f"editor linked ANOTHER user's private dataset to a collection, "
            f"got {resp.status_code}: {resp.text}"
        )

        # Confirm nothing was actually linked
        list_resp = await client.get(
            f"/catalog/collections/{coll_id}/datasets/",
            headers=attacker_headers,
        )
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 0

    async def test_add_authorized_dataset_still_succeeds(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """GUARD: linking a PUBLIC dataset still succeeds for an editor.

        The new write-time authz must not over-block legitimate links.
        """
        editor_headers, _editor_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        admin_id = await get_user_id(test_db_session, "admin")
        public = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Public DS",
            visibility="public",
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Editor Coll {uuid.uuid4().hex[:6]}"},
            headers=editor_headers,
        )
        assert resp.status_code == 201
        coll_id = resp.json()["id"]

        resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(public.id)]},
            headers=editor_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["added"] == 1

    async def test_remove_dataset_from_collection(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """DELETE dataset from collection removes it."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset(
            test_db_session, created_by=admin_id, name="Remove DS"
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Remove Test {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        # Add
        await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )

        # Remove
        resp = await client.delete(
            f"/catalog/collections/{coll_id}/datasets/{ds.id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 204

        # Verify removed
        resp = await client.get(
            f"/catalog/collections/{coll_id}/datasets/",
            headers=admin_auth_header,
        )
        assert resp.json()["total"] == 0

    async def test_dataset_in_multiple_collections(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Same dataset can exist in multiple collections."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset(
            test_db_session, created_by=admin_id, name="Multi Coll DS"
        )

        # Create two collections
        resp1 = await client.post(
            "/catalog/collections/",
            json={"name": f"Multi A {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        resp2 = await client.post(
            "/catalog/collections/",
            json={"name": f"Multi B {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_a = resp1.json()["id"]
        coll_b = resp2.json()["id"]

        # Add same dataset to both
        await client.post(
            f"/catalog/collections/{coll_a}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )
        await client.post(
            f"/catalog/collections/{coll_b}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )

        # Both collections list the dataset
        resp_a = await client.get(
            f"/catalog/collections/{coll_a}/datasets/",
            headers=admin_auth_header,
        )
        resp_b = await client.get(
            f"/catalog/collections/{coll_b}/datasets/",
            headers=admin_auth_header,
        )
        assert resp_a.json()["total"] == 1
        assert resp_b.json()["total"] == 1

        # Dataset detail shows both collections
        resp = await client.get(
            f"/datasets/{ds.id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        colls = resp.json().get("collections", [])
        coll_ids = {c["id"] for c in colls}
        assert coll_a in coll_ids
        assert coll_b in coll_ids

    async def test_add_duplicate_dataset_idempotent(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Adding same dataset twice returns added=0 on second call."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset(
            test_db_session, created_by=admin_id, name="Idempotent DS"
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Idempotent Test {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        # First add
        resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )
        assert resp.json()["added"] == 1

        # Second add (duplicate)
        resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )
        assert resp.json()["added"] == 0


# ---------------------------------------------------------------------------
# SC4: Aggregated extent
# ---------------------------------------------------------------------------


class TestCollectionExtent:
    async def test_collection_extent_computed(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Collection with datasets has non-null extent_bbox and temporal dates."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds1 = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Extent DS 1",
            extent_wkt="POLYGON((-74 40, -74 41, -73 41, -73 40, -74 40))",
            data_vintage_start=date(2020, 1, 1),
            data_vintage_end=date(2020, 12, 31),
        )
        ds2 = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Extent DS 2",
            extent_wkt="POLYGON((-75 39, -75 40, -74 40, -74 39, -75 39))",
            data_vintage_start=date(2021, 6, 1),
            data_vintage_end=date(2022, 6, 30),
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Extent Test {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds1.id), str(ds2.id)]},
            headers=admin_auth_header,
        )

        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["extent_bbox"] is not None
        assert len(data["extent_bbox"]) == 4
        assert data["temporal_start"] == "2020-01-01"
        assert data["temporal_end"] == "2022-06-30"
        assert data["dataset_count"] == 2

    async def test_seam_crossing_collection_keeps_the_spec_bbox(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """A seam-crossing collection keeps the RFC 7946 bbox, west > east.

        The monotonic ``[-180, s, 180, n]`` form is identical to a genuinely
        global collection's bbox, which leaves ``BBoxPreview``'s crossing guard
        unreachable and draws a band across the whole world on the card and the
        detail page. The fixture points sit at lon 179.5, -179.5 and 178.44.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        west = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Fiji West Of Seam",
            extent_wkt=(
                "POLYGON((178.44 -18.14,180 -18.14,180 -16.5,178.44 -16.5,178.44 -18.14))"
            ),
        )
        east = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Fiji East Of Seam",
            extent_wkt=(
                "POLYGON((-180 -18.14,-179.5 -18.14,-179.5 -16.5,-180 -16.5,-180 -18.14))"
            ),
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Seam Collection {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]
        await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(west.id), str(east.id)]},
            headers=admin_auth_header,
        )

        resp = await client.get(
            f"/catalog/collections/{coll_id}", headers=admin_auth_header
        )
        assert resp.status_code == 200
        bbox = resp.json()["extent_bbox"]

        # west > east: the RFC 7946 §5.2 encoding of a crossing, and the only
        # form that survives the wire well enough for the client guard to fire.
        assert bbox[0] > bbox[2]
        assert bbox == pytest.approx([178.44, -18.14, -179.5, -16.5])

    async def test_collection_extent_empty_when_no_datasets(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """Collection with no members has null extents."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Empty Extent {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["extent_bbox"] is None
        assert data["temporal_start"] is None
        assert data["temporal_end"] is None

    async def test_collection_extent_mixed_null_and_present_spatial_extent(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Aggregation over records with NULL spatial_extent must not crash.

        Protects compute_collection_extent in collections/service.py:243-244
        which uses ST_Envelope(ST_Collect(Record.spatial_extent)). ST_Collect
        should safely skip NULL values and return a valid envelope based on
        the non-NULL member.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        # One dataset with a real spatial extent
        ds_with_extent = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="With Extent",
            extent_wkt="POLYGON((-74 40, -74 41, -73 41, -73 40, -74 40))",
        )
        # One dataset with NULL spatial extent (no extent_wkt passed)
        ds_null = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Null Extent",
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Mixed Extent {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        add_resp = await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds_with_extent.id), str(ds_null.id)]},
            headers=admin_auth_header,
        )
        assert add_resp.status_code in (200, 201)

        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        # Must succeed and produce an envelope from the non-NULL member only
        assert resp.status_code == 200
        data = resp.json()
        assert data["extent_bbox"] is not None, (
            "ST_Envelope(ST_Collect(...)) should yield a bbox when at least "
            "one member has a non-NULL spatial_extent"
        )
        assert len(data["extent_bbox"]) == 4
        assert data["dataset_count"] == 2

    async def test_collection_extent_all_null_spatial_extent(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Collection where every member has NULL spatial_extent returns None."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds1 = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Null Ext 1",
        )
        ds2 = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Null Ext 2",
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"All Null Extent {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds1.id), str(ds2.id)]},
            headers=admin_auth_header,
        )

        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["extent_bbox"] is None
        assert data["dataset_count"] == 2


# ---------------------------------------------------------------------------
# SC5: RBAC on member datasets (visibility filtering)
# ---------------------------------------------------------------------------


class TestCollectionVisibility:
    async def test_collection_datasets_respects_visibility(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        viewer_auth_header: dict,
        test_db_session,
    ):
        """Viewer sees only public datasets in a collection, not private ones."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds_public = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="RBAC Public DS",
            visibility="public",
        )
        ds_private = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="RBAC Private DS",
            visibility="private",
        )

        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"RBAC Test {uuid.uuid4().hex[:6]}"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        await client.post(
            f"/catalog/collections/{coll_id}/datasets/",
            json={"dataset_ids": [str(ds_public.id), str(ds_private.id)]},
            headers=admin_auth_header,
        )

        # Admin sees both
        resp = await client.get(
            f"/catalog/collections/{coll_id}/datasets/",
            headers=admin_auth_header,
        )
        assert resp.json()["total"] == 2

        # Viewer sees only public
        resp = await client.get(
            f"/catalog/collections/{coll_id}/datasets/",
            headers=viewer_auth_header,
        )
        assert resp.json()["total"] == 1
        assert resp.json()["datasets"][0]["id"] == str(ds_public.id)

        # Collection detail for viewer shows dataset_count=1
        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=viewer_auth_header,
        )
        assert resp.json()["dataset_count"] == 1


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


class TestListCollections:
    async def test_list_collections(self, client: AsyncClient, admin_auth_header: dict):
        """GET /catalog/collections returns collections with total."""
        name_a = f"List A {uuid.uuid4().hex[:6]}"
        name_b = f"List B {uuid.uuid4().hex[:6]}"
        await client.post(
            "/catalog/collections/",
            json={"name": name_a},
            headers=admin_auth_header,
        )
        await client.post(
            "/catalog/collections/",
            json={"name": name_b},
            headers=admin_auth_header,
        )

        resp = await client.get(
            "/catalog/collections/",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 2
        names = {c["name"] for c in data["collections"]}
        assert name_a in names
        assert name_b in names

    async def test_list_collections_with_datasets_has_counts_and_extents(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """GET /catalog/collections returns correct dataset_count and extent for each collection."""
        admin_id = await get_user_id(test_db_session, "admin")
        ds = await _create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Batch Count DS",
            extent_wkt="POLYGON((-74 40, -74 41, -73 41, -73 40, -74 40))",
            data_vintage_start=date(2023, 1, 1),
            data_vintage_end=date(2023, 12, 31),
        )

        name_with = f"WithDS {uuid.uuid4().hex[:6]}"
        name_empty = f"EmptyDS {uuid.uuid4().hex[:6]}"
        resp = await client.post(
            "/catalog/collections/",
            json={"name": name_with},
            headers=admin_auth_header,
        )
        coll_with_id = resp.json()["id"]
        await client.post(
            "/catalog/collections/",
            json={"name": name_empty},
            headers=admin_auth_header,
        )

        await client.post(
            f"/catalog/collections/{coll_with_id}/datasets/",
            json={"dataset_ids": [str(ds.id)]},
            headers=admin_auth_header,
        )

        resp = await client.get(
            "/catalog/collections/",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        colls = {c["name"]: c for c in resp.json()["collections"]}

        # Collection with datasets: count and extent populated
        assert colls[name_with]["dataset_count"] == 1
        assert colls[name_with]["extent_bbox"] is not None
        assert colls[name_with]["temporal_start"] == "2023-01-01"

        # Empty collection: defaults applied
        assert colls[name_empty]["dataset_count"] == 0
        assert colls[name_empty]["extent_bbox"] is None
        assert colls[name_empty]["temporal_start"] is None

    async def test_get_single_collection(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """GET /catalog/collections/{id} returns correct fields."""
        resp = await client.post(
            "/catalog/collections/",
            json={"name": f"Single Test {uuid.uuid4().hex[:6]}", "description": "desc"},
            headers=admin_auth_header,
        )
        coll_id = resp.json()["id"]

        resp = await client.get(
            f"/catalog/collections/{coll_id}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == coll_id
        assert data["description"] == "desc"
        assert "created_at" in data
        assert "updated_at" in data

    async def test_get_nonexistent_collection(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """GET /catalog/collections/{random_uuid} returns 404."""
        resp = await client.get(
            f"/catalog/collections/{uuid.uuid4()}",
            headers=admin_auth_header,
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Audit integration
# ---------------------------------------------------------------------------


class TestCollectionAudit:
    async def test_collection_create_audit(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """After creating a collection, audit log has a collection.create entry."""
        coll_name = f"Audit Test {uuid.uuid4().hex[:6]}"
        resp = await client.post(
            "/catalog/collections/",
            json={"name": coll_name},
            headers=admin_auth_header,
        )
        assert resp.status_code == 201

        # Check audit logs
        resp = await client.get(
            "/admin/audit-logs/",
            params={"action": "collection.create"},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200
        actions = [log["action"] for log in resp.json()["logs"]]
        assert "collection.create" in actions


async def test_collection_search_orders_and_pages_visible_members(
    client, admin_auth_header, test_db_session, clean_tables
):
    from app.modules.catalog.collections.models import Collection, CollectionDataset

    admin = await get_user_id(test_db_session, "admin")
    public = await create_dataset(
        test_db_session,
        created_by=admin,
        temporal_start=date(2020, 1, 1),
        temporal_end=date(2020, 12, 31),
    )
    private = await create_dataset(
        test_db_session,
        created_by=admin,
        visibility="private",
        temporal_start=date(2024, 1, 1),
        spatial_extent_wkt="POLYGON((-74 40, -74 41, -73 41, -73 40, -74 40))",
    )
    undated = await create_dataset(test_db_session, created_by=admin)
    prefix = uuid.uuid4().hex
    rows = [
        Collection(
            id=uuid.uuid4(),
            name=f"{prefix}%_{i:03}",
            created_at=datetime(2020, 1, 1 + i % 3, tzinfo=UTC),
            updated_at=datetime(2020, 1, 6 - i % 3, tzinfo=UTC),
        )
        for i in range(201)
    ]
    test_db_session.add_all([*rows, Collection(name=f"{prefix}ab000")])
    await test_db_session.flush()
    for row, members in [
        (rows[0], [public, private, undated]),
        (rows[1], [private]),
        (rows[2], [undated]),
    ]:
        test_db_session.add_all(
            [
                CollectionDataset(collection_id=row.id, dataset_id=ds.id)
                for ds in members
            ]
        )
    await test_db_session.commit()

    async def page(search, headers=admin_auth_header, **params):
        resp = await client.get(
            "/catalog/collections/",
            headers=headers,
            params={"search": search, **params},
        )
        assert resp.status_code == 200
        return resp.json()

    needle = f"{prefix.upper()}%_"
    for order in ("asc", "desc"):
        for sort_by in ("name", "created_at", "updated_at"):
            ordered = sorted(
                rows,
                key=lambda row: (getattr(row, sort_by), row.id),
                reverse=order == "desc",
            )
            expected = [str(row.id) for row in ordered]
            ids = []
            for offset in (0, 100, 200):
                result = await page(
                    needle, sort_by=sort_by, sort_dir=order, skip=offset, limit=100
                )
                assert result["total"] == 201
                ids.extend(c["id"] for c in result["collections"])
            assert ids == expected

    last = await page(needle + "200")
    assert last["total"] == 1
    assert last["collections"][0]["name"] == rows[-1].name
    anon = (await page(needle + "000", headers={}))["collections"][0]
    assert anon["dataset_count"] == 2
    assert anon["extent_bbox"] is None
    assert anon["temporal_end"] == "2020-12-31"
    admin_rows = (await page(needle, sort_by="name", sort_dir="asc"))["collections"]
    mixed, ongoing, unknown = admin_rows[:3]
    assert mixed["dataset_count"] == 3
    assert mixed["extent_bbox"] == [-74, 40, -73, 41]
    assert mixed["temporal_start"] == "2020-01-01"
    assert mixed["temporal_end"] is None
    assert ongoing["temporal_start"] == "2024-01-01"
    assert ongoing["temporal_end"] is None
    assert unknown["temporal_start"] is unknown["temporal_end"] is None
