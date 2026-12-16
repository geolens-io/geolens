"""Map saves leave alone the layers and terrain DEM the caller can't read."""

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update

from app.modules.auth.models import Group, GroupMember
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    DatasetGroupGrant,
    Record,
)
from app.modules.catalog.maps import (
    service_diff,
    service_layer_reads,
    service_layer_revision,
)
from app.modules.catalog.maps.models import Map, MapLayer, MapLayerRead

from tests.factories import create_dataset, create_user, get_user_id
from tests.test_api_key_map_author_scope import _key_header, _mint
from tests.test_dataset_group_grants import _new_group
from tests.test_map_dashboard_config import _widget
from tests.test_stale_write import _layer_edit


async def _map_with_hidden_middle_layer(
    client: AsyncClient, admin_auth_header: dict, session
) -> tuple[dict, str, dict[str, str], dict[str, uuid.UUID]]:
    """An editor's map with layers a, hidden, b, stacked in that order, and a
    terrain binding to the hidden layer's DEM. An admin then makes that
    dataset private, so the owner can no longer read it."""
    admin_id = await get_user_id(session, "admin")
    owner_header, _ = await create_user(client, admin_auth_header, "editor")
    datasets = {
        key: await create_dataset(session, created_by=admin_id)
        for key in ("a", "hidden", "b", "c")
    }
    created = await client.post(
        "/maps/", json={"name": f"Owner {uuid.uuid4().hex[:6]}"}, headers=owner_header
    )
    assert created.status_code == 201, created.text
    map_id = created.json()["id"]
    layer_ids = {}
    for sort_order, key in enumerate(("a", "hidden", "b")):
        added = await client.post(
            f"/maps/{map_id}/layers",
            json={"dataset_id": str(datasets[key].id), "sort_order": sort_order},
            headers=owner_header,
        )
        assert added.status_code == 201, added.text
        layer_ids[key] = added.json()["id"]

    await session.execute(
        update(Map)
        .where(Map.id == uuid.UUID(map_id))
        .values(
            terrain_config={
                "enabled": True,
                "source_dataset_id": str(datasets["hidden"].id),
                "exaggeration": 1.0,
            }
        )
    )
    await session.execute(
        update(Record)
        .where(Record.id == datasets["hidden"].record_id)
        .values(visibility="private")
    )
    await session.commit()

    read = await client.get(f"/maps/{map_id}", headers=owner_header)
    assert [layer["id"] for layer in read.json()["layers"]] == [
        layer_ids["a"],
        layer_ids["b"],
    ]
    assert read.json()["terrain_config"] is None
    return (
        owner_header,
        map_id,
        layer_ids,
        {key: ds.id for key, ds in datasets.items()},
    )


async def _stored_stack(session, map_id: str) -> list[str]:
    session.expire_all()
    rows = await session.execute(
        select(MapLayer.id)
        .where(MapLayer.map_id == uuid.UUID(map_id))
        .order_by(MapLayer.sort_order, MapLayer.id)
    )
    return [str(layer_id) for layer_id in rows.scalars().all()]


async def _stored_terrain(session, map_id: str) -> dict | None:
    session.expire_all()
    return await session.scalar(
        select(Map.terrain_config).where(Map.id == uuid.UUID(map_id))
    )


def _layer_input(layer_id: str, dataset_id: uuid.UUID, sort_order: int) -> dict:
    return {"id": layer_id, "dataset_id": str(dataset_id), "sort_order": sort_order}


async def test_full_replace_keeps_hidden_layer_and_deletes_left_out_visible_one(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner, map_id, ids, ds = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )

    swapped = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                _layer_input(ids["a"], ds["a"], 2),
                {"dataset_id": str(ds["c"]), "sort_order": 0},
                _layer_input(ids["b"], ds["b"], 1),
            ]
        },
        headers=owner,
    )
    assert swapped.status_code == 200, swapped.text
    assert ids["hidden"] not in {layer["id"] for layer in swapped.json()["layers"]}
    assert len(swapped.json()["layers"]) == 3
    assert swapped.json()["terrain_config"] is None
    stack = await _stored_stack(test_db_session, map_id)
    assert stack[1:] == [ids["hidden"], ids["b"], ids["a"]]
    ids["c"] = stack[0]

    dropped = await client.put(
        f"/maps/{map_id}",
        json={"layers": [_layer_input(ids["a"], ds["a"], 0)]},
        headers=owner,
    )
    assert dropped.status_code == 200, dropped.text
    assert await _stored_stack(test_db_session, map_id) == [ids["hidden"], ids["a"]]


async def test_full_replace_counts_hidden_layers_against_the_cap(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    owner, map_id, ids, ds = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    monkeypatch.setattr(service_diff, "_MAX_LAYERS_PER_MAP", 2)

    over = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                _layer_input(ids["a"], ds["a"], 0),
                _layer_input(ids["b"], ds["b"], 1),
            ]
        },
        headers=owner,
    )
    assert over.status_code == 400, over.text
    assert await _stored_stack(test_db_session, map_id) == [
        ids["a"],
        ids["hidden"],
        ids["b"],
    ]


async def test_public_map_full_replace_ignores_hidden_non_public_layer(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner, map_id, ids, ds = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    await test_db_session.execute(
        update(Map).where(Map.id == uuid.UUID(map_id)).values(visibility="public")
    )
    await test_db_session.commit()

    saved = await client.put(
        f"/maps/{map_id}",
        json={
            "layers": [
                _layer_input(ids["b"], ds["b"], 0),
                _layer_input(ids["a"], ds["a"], 1),
            ]
        },
        headers=owner,
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_stack(test_db_session, map_id) == [
        ids["b"],
        ids["hidden"],
        ids["a"],
    ]


async def test_save_naming_no_dem_keeps_hidden_terrain_binding(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner, map_id, _, ds = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    stored = await _stored_terrain(test_db_session, map_id)

    for terrain in (None, {"enabled": False, "exaggeration": 2.0}):
        saved = await client.put(
            f"/maps/{map_id}",
            json={"name": "Renamed", "terrain_config": terrain},
            headers=owner,
        )
        assert saved.status_code == 200, saved.text
        assert await _stored_terrain(test_db_session, map_id) == stored

    history = await client.get(f"/maps/{map_id}/history", headers=owner)
    assert "map.terrain_update" not in {
        event["action"] for event in history.json()["events"]
    }

    rebound = {"enabled": True, "source_dataset_id": str(ds["a"]), "exaggeration": 1.5}
    replaced = await client.put(
        f"/maps/{map_id}", json={"terrain_config": rebound}, headers=owner
    )
    assert replaced.status_code == 200, replaced.text
    assert await _stored_terrain(test_db_session, map_id) == rebound


async def test_patch_order_keeps_hidden_layer_in_place(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner, map_id, ids, _ = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )

    unchanged = await client.patch(
        f"/maps/{map_id}/layers",
        json={"order": [ids["a"], ids["b"]]},
        headers=owner,
    )
    assert unchanged.status_code == 200, unchanged.text
    assert await _stored_stack(test_db_session, map_id) == [
        ids["a"],
        ids["hidden"],
        ids["b"],
    ]

    swapped = await client.patch(
        f"/maps/{map_id}/layers",
        json={"order": [ids["hidden"], ids["b"], ids["a"]]},
        headers=owner,
    )
    assert swapped.status_code == 200, swapped.text
    assert await _stored_stack(test_db_session, map_id) == [
        ids["b"],
        ids["hidden"],
        ids["a"],
    ]


async def test_hidden_layer_rules_widen_nothing(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """A non-owner still can't save, and the owner can still delete by id."""
    owner, map_id, ids, ds = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    other, _ = await create_user(client, admin_auth_header, "editor")

    put = await client.put(
        f"/maps/{map_id}",
        json={"layers": [_layer_input(ids["a"], ds["a"], 0)]},
        headers=other,
    )
    # The map is private, so a non-owner can't tell it exists.
    assert put.status_code == 404, put.text
    patch = await client.patch(
        f"/maps/{map_id}/layers", json={"order": [ids["b"], ids["a"]]}, headers=other
    )
    assert patch.status_code == 404, patch.text
    assert await _stored_stack(test_db_session, map_id) == [
        ids["a"],
        ids["hidden"],
        ids["b"],
    ]

    removed = await client.patch(
        f"/maps/{map_id}/layers", json={"removed": [ids["hidden"]]}, headers=owner
    )
    assert removed.status_code == 200, removed.text
    assert await _stored_stack(test_db_session, map_id) == [ids["a"], ids["b"]]


@pytest.mark.parametrize("via_group", [False, True])
async def test_full_save_preserves_a_layer_revealed_since_read(
    client: AsyncClient, admin_auth_header, test_db_session, via_group
) -> None:
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    if via_group:
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="restricted")
        )
        group = Group(name=f"Editors {uuid.uuid4()}")
        db.add(group)
        await db.flush()
        db.add(DatasetGroupGrant(dataset_id=datasets["hidden"], group_id=group.id))
        owner_id = await db.scalar(select(Map.created_by).where(Map.id == mid))
        group_id = group.id

    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map).where(Map.id == mid).values(dashboard_config={"widgets": [widget]})
    )
    await db.commit()
    previous = (await client.get(path, headers=owner)).json()
    shown = [ids["a"], ids["b"]]
    assert [layer["id"] for layer in previous["layers"]] == shown
    assert previous["dashboard_config"] is None and previous["terrain_config"] is None

    if via_group:
        db.add(GroupMember(group_id=group_id, user_id=owner_id))
    else:
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="public")
        )
    await db.commit()
    current = (await client.get(path, headers=owner)).json()
    visible = [layer["id"] for layer in current["layers"]]
    assert visible == [ids["a"], ids["hidden"], ids["b"]]
    assert current["updated_at"] == previous["updated_at"]
    assert current["dashboard_config"]["widgets"][0]["id"] == widget["id"]
    assert current["terrain_config"]["source_dataset_id"] == str(datasets["hidden"])

    body = {
        "layers": [
            _layer_input(ids[key], datasets[key], i) for i, key in enumerate(("a", "b"))
        ],
        "expected_updated_at": previous["updated_at"],
        "terrain_config": None,
        "dashboard_config": None,
    }
    for guard in (
        {"expected_layer_ids": shown},
        {"expected_updated_at": previous["updated_at"]},
    ):
        dashboard = await client.put(
            path, headers=owner, json={**guard, "dashboard_config": None}
        )
        assert dashboard.status_code == 409, dashboard.text
        assert dashboard.json()["detail"]["code"] == "stale_write"
        assert (await client.get(path, headers=owner)).json() == current
    for guard in ({}, {"expected_layer_ids": shown}):
        saved = await client.put(path, headers=owner, json={**body, **guard})
        assert saved.status_code == 409, saved.text
        assert saved.json()["detail"]["code"] == "stale_write"
        assert (await client.get(path, headers=owner)).json() == current

    if via_group:
        await db.execute(delete(GroupMember).where(GroupMember.group_id == group_id))
    else:
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="private")
        )
    await db.commit()
    stale = await client.put(
        path, headers=owner, json={**body, "expected_layer_ids": visible}
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_write"
    assert await _stored_stack(db, map_id) == visible
    assert await _stored_terrain(db, map_id) is not None
    assert (await db.scalar(select(Map.dashboard_config).where(Map.id == mid)))[
        "widgets"
    ] == [widget]

    if via_group:
        db.add(GroupMember(group_id=group_id, user_id=owner_id))
    else:
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="public")
        )
    await db.commit()
    fresh = (await client.get(path, headers=owner)).json()
    saved = await client.put(
        path,
        headers=owner,
        json={**body, "expected_layer_ids": [layer["id"] for layer in fresh["layers"]]},
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_stack(db, map_id) == shown
    assert await _stored_terrain(db, map_id) is None
    assert await db.scalar(select(Map.dashboard_config).where(Map.id == mid)) is None


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("dashboard_only", [False, True])
async def test_timestamp_only_removal_with_unchanged_visibility(
    client, admin_auth_header, test_db_session, partial, dashboard_only
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    if not partial:
        await db.execute(
            delete(MapLayer).where(MapLayer.id == uuid.UUID(ids["hidden"]))
        )
    visible = _widget("indicator", ids["b"])
    hidden = _widget("indicator", ids["hidden"])
    widgets = [visible, hidden] if partial else [visible]
    await db.execute(
        update(Map)
        .where(Map.id == mid)
        .values(dashboard_config={"widgets": widgets}, terrain_config=None)
    )
    await db.commit()
    read = (await client.get(path, headers=owner)).json()
    assert [layer["id"] for layer in read["layers"]] == [ids["a"], ids["b"]]
    assert [w["id"] for w in read["dashboard_config"]["widgets"]] == [visible["id"]]
    body = {"expected_updated_at": read["updated_at"], "dashboard_config": None}
    if not dashboard_only:
        body["layers"] = [_layer_input(ids["a"], datasets["a"], 0)]
    saved = await client.put(path, headers=owner, json=body)
    assert saved.status_code == 200, saved.text
    expected = [ids["a"]]
    if partial:
        expected.append(ids["hidden"])
    if dashboard_only:
        expected.append(ids["b"])
    assert await _stored_stack(db, map_id) == expected
    stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
    assert (stored or {}).get("widgets", []) == ([hidden] if partial else [])


async def test_timestamp_only_terrain_clear_checks_the_last_save_response(
    client, admin_auth_header, test_db_session
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    previous = await client.put(path, headers=owner, json={"name": "Edited"})
    assert previous.status_code == 200, previous.text
    assert previous.json()["terrain_config"] is None
    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    # A second tab must not let the first silently clear a newly visible DEM.
    fresh = (await client.get(path, headers=owner)).json()
    assert fresh["updated_at"] == previous.json()["updated_at"]
    assert fresh["terrain_config"]["source_dataset_id"] == str(datasets["hidden"])
    refused = await client.put(
        path,
        headers=owner,
        json={
            "terrain_config": None,
            "expected_updated_at": previous.json()["updated_at"],
        },
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "stale_write"
    assert await _stored_terrain(db, map_id) is not None

    # A new version starts with the visibility in its own response.
    renamed = await client.put(path, headers=owner, json={"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    saved = await client.put(
        path,
        headers=owner,
        json={
            "layers": [],
            "terrain_config": None,
            "expected_updated_at": renamed.json()["updated_at"],
        },
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_terrain(db, map_id) is None
    assert await _stored_stack(db, map_id) == []


async def test_resending_a_revoked_dataset_is_forbidden_before_the_revision_check(
    client, admin_auth_header, test_db_session
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    read = (await client.get(path, headers=owner)).json()
    await db.execute(
        update(Record)
        .where(
            Record.id
            == select(Dataset.record_id)
            .where(Dataset.id == datasets["b"])
            .scalar_subquery()
        )
        .values(visibility="private")
    )
    await db.commit()
    saved = await client.put(
        path,
        headers=owner,
        json={
            "expected_updated_at": read["updated_at"],
            "expected_layer_ids": [layer["id"] for layer in read["layers"]],
            "layers": [
                _layer_input(ids[key], datasets[key], i)
                for i, key in enumerate(("a", "b"))
            ],
        },
    )
    assert saved.status_code == 403, saved.text
    assert saved.json()["detail"]["datasets"] == [str(datasets["b"])]
    assert set(await _stored_stack(db, map_id)) == set(ids.values())


async def test_intentional_removal_of_a_visible_layer_needs_evidence_of_the_read(
    client, admin_auth_header, test_db_session
):
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    path = f"/maps/{map_id}"
    # Two tabs have the same timestamp. One saw b, the other did not.
    db = test_db_session
    record = (
        select(Dataset.record_id).where(Dataset.id == datasets["b"]).scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="private")
    )
    await db.commit()
    partial = (await client.get(path, headers=owner)).json()
    assert [layer["id"] for layer in partial["layers"]] == [ids["a"]]
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    read = (await client.get(path, headers=owner)).json()
    assert partial["updated_at"] == read["updated_at"]
    body = {
        "layers": [_layer_input(ids["a"], datasets["a"], 0)],
        "expected_updated_at": read["updated_at"],
    }
    ambiguous = await client.put(path, headers=owner, json=body)
    assert ambiguous.status_code == 409, ambiguous.text
    assert ambiguous.json()["detail"]["code"] == "stale_write"
    assert set(await _stored_stack(test_db_session, map_id)) == set(ids.values())
    saved = await client.put(
        path,
        headers=owner,
        json={**body, "expected_layer_ids": [layer["id"] for layer in read["layers"]]},
    )
    assert saved.status_code == 200, saved.text
    assert set(await _stored_stack(test_db_session, map_id)) == {
        ids["a"],
        ids["hidden"],
    }


async def test_timestamp_only_removal_with_another_saved_layer_on_the_same_dataset(
    client, admin_auth_header, test_db_session
):
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, test_db_session
    )
    path = f"/maps/{map_id}"
    added = await client.post(
        f"{path}/layers", headers=owner, json={"dataset_id": str(datasets["a"])}
    )
    assert added.status_code == 201, added.text
    read = (await client.get(path, headers=owner)).json()
    saved = await client.put(
        path,
        headers=owner,
        json={
            "expected_updated_at": read["updated_at"],
            "layers": [
                _layer_input(ids[key], datasets[key], index)
                for index, key in enumerate(("a", "b"))
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    assert set(await _stored_stack(test_db_session, map_id)) == set(ids.values())


async def test_timestamp_only_dashboard_removal_when_the_editor_names_the_layer(
    client, admin_auth_header, test_db_session
):
    db = test_db_session
    owner, map_id, ids, _ = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    hidden = _widget("indicator", ids["hidden"])
    visible = _widget("indicator", ids["a"])
    await db.execute(
        update(Map)
        .where(Map.id == uuid.UUID(map_id))
        .values(dashboard_config={"widgets": [visible, hidden]})
    )
    await db.commit()
    read = (await client.get(path, headers=owner)).json()
    replacement = _widget("indicator", ids["a"])
    saved = await client.put(
        path,
        headers=owner,
        json={
            "expected_updated_at": read["updated_at"],
            "dashboard_config": {"widgets": [replacement]},
        },
    )
    assert saved.status_code == 200, saved.text
    stored = await db.scalar(
        select(Map.dashboard_config).where(Map.id == uuid.UUID(map_id))
    )
    assert {widget["id"] for widget in stored["widgets"]} == {
        hidden["id"],
        replacement["id"],
    }


@pytest.mark.parametrize(
    "race", ["late_commit", "revoked_after_check", "hidden_at_check"]
)
async def test_membership_race_preserves_unseen_layer_widgets_and_terrain(
    client, admin_auth_header, test_db_session, monkeypatch, race
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    owner_id = await db.scalar(select(Map.created_by).where(Map.id == mid))
    group = Group(name=f"Editors {uuid.uuid4()}")
    db.add(group)
    await db.flush()
    group_id = group.id
    source = datasets["hidden"]
    record = select(Dataset.record_id).where(Dataset.id == source).scalar_subquery()
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="restricted")
    )
    db.add(DatasetGroupGrant(dataset_id=source, group_id=group_id))
    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map).where(Map.id == mid).values(dashboard_config={"widgets": [widget]})
    )
    await db.commit()

    # Membership added_at is the transaction start, even if the grant is
    # written and committed after a different connection edits and reads the map.
    if race == "late_commit":
        await db.scalar(select(func.now()))
    renamed = await client.put(
        path, headers=owner, json={"name": f"Edited {uuid.uuid4()}"}
    )
    assert renamed.status_code == 200, renamed.text
    previous = (await client.get(path, headers=owner)).json()
    assert previous["dashboard_config"] is None and previous["terrain_config"] is None
    db.add(GroupMember(group_id=group_id, user_id=owner_id))
    await db.commit()
    if race == "late_commit":
        added = await db.scalar(
            select(GroupMember.added_at).where(GroupMember.group_id == group_id)
        )
        assert added < await db.scalar(select(Map.updated_at).where(Map.id == mid))

    original = service_layer_revision.readable_dataset_ids
    changed = False

    async def change_during_check(session, dataset_ids, user):
        nonlocal changed
        if source not in dataset_ids or changed:
            return await original(session, dataset_ids, user)
        changed = True
        if race == "revoked_after_check":
            visible = await original(session, dataset_ids, user)
            assert source in visible
        await db.execute(delete(GroupMember).where(GroupMember.group_id == group_id))
        await db.commit()
        if race == "hidden_at_check":
            visible = await original(session, dataset_ids, user)
            assert source not in visible
            db.add(GroupMember(group_id=group_id, user_id=owner_id))
            await db.commit()
        return visible

    body = {
        "layers": [
            _layer_input(ids[key], datasets[key], index)
            for index, key in enumerate(("a", "b"))
        ],
        "expected_updated_at": previous["updated_at"],
        "terrain_config": None,
        "dashboard_config": None,
    }
    if race != "late_commit":
        monkeypatch.setattr(
            service_layer_revision, "readable_dataset_ids", change_during_check
        )
    if race == "hidden_at_check":
        body["expected_layer_ids"] = [layer["id"] for layer in previous["layers"]]
    saved = await client.put(path, headers=owner, json=body)
    if race != "late_commit":
        assert changed
    if race == "hidden_at_check":
        assert saved.status_code == 200, saved.text
    else:
        assert saved.status_code == 409, saved.text
        assert saved.json()["detail"]["code"] == "stale_write"
    assert await _stored_stack(db, map_id) == [ids["a"], ids["hidden"], ids["b"]]
    terrain = await _stored_terrain(db, map_id)
    assert terrain and terrain["source_dataset_id"] == str(source)
    dashboard = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
    assert dashboard["widgets"][0]["id"] == widget["id"]


@pytest.mark.parametrize(
    "terrain_only", [False, True], ids=["map-lock-layer", "receipt-lock-terrain"]
)
async def test_editor_refetch_only_waits_when_the_saved_view_must_narrow(
    client, admin_auth_header, test_db_session, terrain_only
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    source = datasets["hidden" if terrain_only else "b"]
    record = select(Dataset.record_id).where(Dataset.id == source).scalar_subquery()
    visibility = update(Record).where(Record.id == record)
    if terrain_only:
        await db.execute(
            delete(MapLayer).where(MapLayer.id == uuid.UUID(ids["hidden"]))
        )
        await db.execute(visibility.values(visibility="public"))
        await db.commit()
    saved = await client.put(path, headers=owner, json={"name": "Edited"})
    assert saved.status_code == 200, saved.text
    stamp = saved.json()["updated_at"]
    parent = select(Map.id).where(Map.id == mid)
    child = select(MapLayerRead.map_id).where(MapLayerRead.map_id == mid)
    lock = (child if terrain_only else parent).with_for_update()
    assert await db.scalar(lock) == mid
    refetch = await client.get(path, headers=owner)
    assert refetch.status_code == 200, refetch.text
    assert refetch.json()["updated_at"] == stamp
    await db.rollback()

    await db.execute(visibility.values(visibility="private"))
    await db.commit()
    assert await db.scalar(lock) == mid
    # test-wait: bound a regression that loses the database lock timeout.
    async with asyncio.timeout(10):
        blocked = await client.get(path, headers=owner)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["code"] == "catalog_lock_conflict"
    # A failed child write must have released its key share on the parent.
    assert await db.scalar(parent.with_for_update(nowait=True)) == mid
    await db.rollback()

    retry = await client.get(path, headers=owner)
    assert retry.status_code == 200, retry.text
    assert retry.json()["updated_at"] == stamp
    assert retry.json()["terrain_config"] is None
    assert len(retry.json()["layers"]) == (2 if terrain_only else 1)
    await db.execute(visibility.values(visibility="public"))
    await db.commit()
    assert await db.scalar(lock) == mid
    restored = await client.get(path, headers=owner)
    assert restored.status_code == 200, restored.text
    assert [layer["id"] for layer in restored.json()["layers"]] == [ids["a"], ids["b"]]
    if terrain_only:
        assert restored.json()["terrain_config"]["source_dataset_id"] == str(source)
    await db.rollback()
    clear = {"terrain_config": None} if terrain_only else {"layers": []}
    refused = await client.put(
        path, headers=owner, json={"expected_updated_at": stamp, **clear}
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "stale_write"


async def test_a_delayed_read_cannot_replace_the_editors_newer_view(
    client, admin_auth_header, test_db_session, monkeypatch
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    ready, resume = asyncio.Event(), asyncio.Event()
    remember = service_layer_reads.remember_layer_read

    async def delay_snapshot(*args):
        ready.set()
        await resume.wait()
        await remember(*args)

    monkeypatch.setattr(service_layer_reads, "remember_layer_read", delay_snapshot)
    async with asyncio.TaskGroup() as tasks:
        delayed = tasks.create_task(client.get(path, headers=owner))
        # test-wait: the old snapshot must finish rendering before the grant.
        await asyncio.wait_for(ready.wait(), 10)
        record = (
            select(Dataset.record_id)
            .where(Dataset.id == datasets["hidden"])
            .scalar_subquery()
        )
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="public")
        )
        await db.commit()
        edit = await client.put(path, headers=owner, json={"name": "New version"})
        assert edit.status_code == 200, edit.text
        resume.set()
    old = delayed.result().json()
    assert [layer["id"] for layer in old["layers"]] == [ids["a"], ids["b"]]
    assert edit.json()["updated_at"] != old["updated_at"]
    assert len(edit.json()["layers"]) == 3
    saved = await client.put(
        path,
        headers=owner,
        json={"expected_updated_at": edit.json()["updated_at"], "layers": []},
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_stack(db, map_id) == []


async def test_single_layer_add_header_allows_immediate_timestamp_only_removal(
    client, admin_auth_header, test_db_session
):
    admin = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(test_db_session, created_by=admin)
    created = await client.post(
        "/maps/", headers=admin_auth_header, json={"name": "One layer"}
    )
    path = f"/maps/{created.json()['id']}"
    added = await client.post(
        f"{path}/layers",
        headers=admin_auth_header,
        json={"dataset_id": str(dataset.id)},
    )
    assert added.status_code == 201, added.text
    saved = await client.put(
        path,
        headers=admin_auth_header,
        json={
            "expected_updated_at": added.headers["X-GeoLens-Map-Updated-At"],
            "layers": [],
        },
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_stack(test_db_session, created.json()["id"]) == []


@pytest.mark.parametrize("operation", ["add", "remove", "unversioned_remove", "bulk"])
async def test_partial_layer_version_carries_forward_only_the_editors_view(
    client, admin_auth_header, test_db_session, operation
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map).where(Map.id == mid).values(dashboard_config={"widgets": [widget]})
    )
    await db.commit()
    read = (await client.get(path, headers=owner)).json()
    params = {"expected_updated_at": read["updated_at"]}
    if operation == "add":
        changed = await client.post(
            f"{path}/layers",
            params=params,
            headers=owner,
            json={"dataset_id": str(datasets["c"])},
        )
        assert changed.status_code == 201, changed.text
        stamp = changed.headers["X-GeoLens-Map-Updated-At"]
        ids["c"] = changed.json()["id"]
    elif operation in {"remove", "unversioned_remove"}:
        changed = await client.delete(
            f"{path}/layers/{ids['b']}",
            headers=owner,
            params=params if operation == "remove" else {},
        )
        assert changed.status_code == 204, changed.text
        stamp = changed.headers["X-GeoLens-Map-Updated-At"]
        del ids["b"]
    else:
        changed = await client.post(
            f"{path}/layers/bulk-delete",
            headers=owner,
            json={**params, "layer_ids": [ids["b"], str(uuid.uuid4())]},
        )
        assert changed.status_code == 200, changed.text
        stamp = changed.json()["updated_at"]
        del ids["b"]
    assert stamp != read["updated_at"]

    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    other_tab = (await client.get(path, headers=owner)).json()
    assert other_tab["updated_at"] == stamp
    assert {layer["id"] for layer in other_tab["layers"]} == set(ids.values())
    # Do not include a terrain clear in this attempt: the layer guard must
    # reject it even without a second reason for conflict.
    refused = await client.put(
        path,
        headers=owner,
        json={
            "expected_updated_at": stamp,
            "layers": [
                _layer_input(ids[k], datasets[k], i)
                for i, k in enumerate(ids)
                if k != "hidden"
            ],
            "dashboard_config": None,
        },
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "stale_write"
    assert set(await _stored_stack(db, map_id)) == set(ids.values())
    assert (await _stored_terrain(db, map_id))["source_dataset_id"] == str(
        datasets["hidden"]
    )
    stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
    assert stored["widgets"] == [widget]

    # Only a versioned edit established which view the draft started from.
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="private")
    )
    await db.commit()
    body = {"expected_updated_at": stamp, "layers": []}
    if operation == "unversioned_remove":
        ambiguous = await client.put(path, headers=owner, json=body)
        assert ambiguous.status_code == 409, ambiguous.text
        assert ambiguous.json()["detail"]["code"] == "stale_write"
        assert set(await _stored_stack(db, map_id)) == set(ids.values())
        confirmed = (await client.get(path, headers=owner)).json()
        body["expected_layer_ids"] = [layer["id"] for layer in confirmed["layers"]]
    saved = await client.put(path, headers=owner, json=body)
    assert saved.status_code == 200, saved.text
    assert await _stored_stack(db, map_id) == [ids["hidden"]]


@pytest.mark.parametrize("add_layer", [False, True])
async def test_layer_ids_do_not_confirm_a_newly_visible_standalone_dem(
    client, admin_auth_header, test_db_session, add_layer
):
    db = test_db_session
    owner, map_id, _, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    await db.execute(delete(MapLayer).where(MapLayer.map_id == uuid.UUID(map_id)))
    await db.commit()
    previous = (await client.get(path, headers=owner)).json()
    assert previous["terrain_config"] is None and not previous["layers"]
    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    stamp = previous["updated_at"]
    expected_ids = []
    if add_layer:
        added = await client.post(
            f"{path}/layers",
            headers=owner,
            json={"dataset_id": str(datasets["hidden"])},
        )
        assert added.status_code == 201, added.text
        stamp = added.headers["X-GeoLens-Map-Updated-At"]
        expected_ids.append(added.json()["id"])
    fresh = (await client.get(path, headers=owner)).json()
    assert fresh["updated_at"] == stamp
    assert fresh["terrain_config"]["source_dataset_id"] == str(datasets["hidden"])
    body = {
        "expected_updated_at": stamp,
        "expected_layer_ids": expected_ids,
        "terrain_config": None,
        "dashboard_config": None,
    }
    for proof in ({}, {"expected_terrain_dataset_id": str(datasets["a"])}):
        refused = await client.put(path, headers=owner, json={**body, **proof})
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "stale_write"
        assert (await _stored_terrain(db, map_id))["source_dataset_id"] == str(
            datasets["hidden"]
        )
    saved = await client.put(
        path,
        headers=owner,
        json={
            **body,
            "expected_terrain_dataset_id": fresh["terrain_config"]["source_dataset_id"],
        },
    )
    assert saved.status_code == 200, saved.text
    assert await _stored_terrain(db, map_id) is None


async def test_adding_a_layer_does_not_confirm_an_unseen_sibling_on_the_same_dataset(
    client, admin_auth_header, test_db_session
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map).where(Map.id == mid).values(dashboard_config={"widgets": [widget]})
    )
    await db.commit()
    read = (await client.get(path, headers=owner)).json()
    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    added = await client.post(
        f"{path}/layers", headers=owner, json={"dataset_id": str(datasets["hidden"])}
    )
    assert added.status_code == 201, added.text
    layer = added.json()
    rows = [*read["layers"], layer]
    for change in (
        {"dashboard_config": {"widgets": [_widget("indicator", layer["id"])]}},
        {
            "layers": [
                _layer_input(item["id"], item["dataset_id"], i)
                for i, item in enumerate(rows)
            ]
        },
    ):
        saved = await client.put(
            path,
            headers=owner,
            json={
                **change,
                "expected_updated_at": added.headers["X-GeoLens-Map-Updated-At"],
            },
        )
        assert saved.status_code == 409, saved.text
        assert saved.json()["detail"]["code"] == "stale_write"
        assert ids["hidden"] in await _stored_stack(db, map_id)
        stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
        assert stored["widgets"] == [widget]


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("operation", ["add", "remove", "bulk_remove", "missing"])
async def test_layer_response_does_not_inherit_another_tabs_newer_view(
    client, admin_auth_header, test_db_session, operation, guarded
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map).where(Map.id == mid).values(dashboard_config={"widgets": [widget]})
    )
    await db.commit()
    key = await _mint(client, owner, "full") if operation == "bulk_remove" else None
    actor = _key_header(key) if key else owner
    draft = (await client.get(path, headers=actor)).json()
    assert draft["terrain_config"] is None and not draft["dashboard_config"]
    record = (
        select(Dataset.record_id)
        .where(Dataset.id == datasets["hidden"])
        .scalar_subquery()
    )
    await db.execute(
        update(Record).where(Record.id == record).values(visibility="public")
    )
    await db.commit()
    renamed = await client.put(path, headers=owner, json={"name": "Second tab"})
    assert renamed.status_code == 200, renamed.text
    newer = renamed.json()
    assert newer["updated_at"] != draft["updated_at"]
    assert {layer["id"] for layer in newer["layers"]} == set(ids.values())
    assert newer["terrain_config"]["source_dataset_id"] == str(datasets["hidden"])

    missing = operation == "missing"
    args = (
        client,
        actor,
        map_id,
        str(uuid.uuid4()) if missing else ids["b"],
        str(datasets["c"]),
        "bulk_remove" if missing else operation,
    )
    stale = await _layer_edit(*args, expected=draft["updated_at"])
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_write"
    changed = await _layer_edit(
        *args, expected=newer["updated_at"] if guarded else None
    )
    assert changed.is_success, changed.text
    if operation == "add":
        ids["c"] = changed.json()["id"]
    elif not missing:
        del ids["b"]
    stamp = (
        changed.headers.get("X-GeoLens-Map-Updated-At") or changed.json()["updated_at"]
    )
    assert (stamp == newer["updated_at"]) == missing
    layers = [
        _layer_input(ids[key], datasets[key], i)
        for i, key in enumerate(ids)
        if key != "hidden"
    ]
    changes = {"terrain_config": None, "layers": layers, "dashboard_config": None}
    if not guarded:
        # Each omission must fail on its own, even after the other tab refreshes.
        fresh = (await client.get(path, headers=owner)).json()
        assert fresh["updated_at"] == stamp
        for field, value in changes.items():
            refused = await client.put(
                path, headers=actor, json={"expected_updated_at": stamp, field: value}
            )
            assert refused.status_code == 409, field
            assert refused.json()["detail"]["code"] == "stale_write"
        assert set(await _stored_stack(db, map_id)) == set(ids.values())
        assert (await _stored_terrain(db, map_id))["source_dataset_id"] == str(
            datasets["hidden"]
        )
        stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
        assert stored["widgets"] == [widget]
        changes["expected_layer_ids"] = [layer["id"] for layer in fresh["layers"]]
        changes["expected_terrain_dataset_id"] = fresh["terrain_config"][
            "source_dataset_id"
        ]
    saved = await client.put(
        path, headers=actor, json={"expected_updated_at": stamp, **changes}
    )
    assert saved.status_code == 200, saved.text
    assert ids["hidden"] not in await _stored_stack(db, map_id)
    assert await _stored_terrain(db, map_id) is None
    if key:
        revoked = await client.delete(f"/auth/api-keys/{key['id']}", headers=owner)
        assert revoked.status_code in (200, 204), revoked.text


@pytest.mark.parametrize(
    "scenario",
    [
        "grant_after",
        "rename_before",
        "rename_before_noop",
        "unchanged",
        "last_group",
        "checked_noop",
    ],
)
async def test_group_timestamp_protects_the_draft_that_changed_sharing(
    client, admin_auth_header, test_db_session, scenario
):
    db = test_db_session
    owner, map_id, ids, datasets = await _map_with_hidden_middle_layer(
        client, admin_auth_header, db
    )
    path = f"/maps/{map_id}"
    mid = uuid.UUID(map_id)
    widget = _widget("indicator", ids["hidden"])
    await db.execute(
        update(Map)
        .where(Map.id == mid)
        .values(
            visibility="private" if scenario == "last_group" else "internal",
            dashboard_config={"widgets": [widget]},
        )
    )
    await db.commit()
    group_id = await _new_group(client, admin_auth_header, [])
    attached = await client.put(
        f"{path}/groups/",
        headers=admin_auth_header,
        json={"group_ids": [group_id], "confirm": "map_only"},
    )
    assert attached.status_code == 200, attached.text

    async def grant():
        record = (
            select(Dataset.record_id)
            .where(Dataset.id == datasets["hidden"])
            .scalar_subquery()
        )
        await db.execute(
            update(Record).where(Record.id == record).values(visibility="public")
        )
        await db.commit()

    if scenario == "unchanged":
        await grant()
    draft = (await client.get(path, headers=owner)).json()
    before = draft["updated_at"]
    noop = scenario in {"rename_before_noop", "checked_noop"}
    sharing = {"group_ids": [group_id] if noop else []}
    if scenario.startswith("rename_before"):
        await grant()
        renamed = await client.put(path, headers=owner, json={"name": "Second tab"})
        assert renamed.status_code == 200, renamed.text
        before = renamed.json()["updated_at"]
        assert before != draft["updated_at"]
        assert renamed.json()["terrain_config"]["source_dataset_id"] == str(
            datasets["hidden"]
        )
    else:
        sharing["expected_updated_at"] = before

    response = await client.put(f"{path}/groups/", headers=owner, json=sharing)
    assert response.status_code == 200, response.text
    stamp = response.json()["updated_at"]
    assert (stamp == before) == noop
    if scenario == "grant_after":
        await grant()
    if scenario in {"grant_after", "rename_before", "rename_before_noop"}:
        assert draft["terrain_config"] is None and not draft["dashboard_config"]
        other_tab = (await client.get(path, headers=owner)).json()
        assert other_tab["updated_at"] == stamp
        assert {layer["id"] for layer in other_tab["layers"]} == set(ids.values())
        assert other_tab["terrain_config"]["source_dataset_id"] == str(
            datasets["hidden"]
        )
        attempts = {
            "layers": [
                _layer_input(ids[key], datasets[key], i)
                for i, key in enumerate(("a", "b"))
            ],
            "dashboard_config": None,
            "terrain_config": None,
        }
        for field, value in attempts.items():
            refused = await client.put(
                path, headers=owner, json={"expected_updated_at": stamp, field: value}
            )
            assert refused.status_code == 409, field
            assert refused.json()["detail"]["code"] == "stale_write"
        assert set(await _stored_stack(db, map_id)) == set(ids.values())
        assert (await _stored_terrain(db, map_id))["source_dataset_id"] == str(
            datasets["hidden"]
        )
        stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
        assert stored["widgets"] == [widget]
        return

    # No intervening GET. The draft may only omit what it was shown.
    saved = await client.put(
        path,
        headers=owner,
        json={
            "expected_updated_at": stamp,
            "layers": [],
            "dashboard_config": None,
            "terrain_config": None,
        },
    )
    assert saved.status_code == 200, saved.text
    stored = await db.scalar(select(Map.dashboard_config).where(Map.id == mid))
    if scenario == "unchanged":
        assert stored is None
        assert await _stored_stack(db, map_id) == []
        assert await _stored_terrain(db, map_id) is None
    else:
        assert await _stored_stack(db, map_id) == [ids["hidden"]]
        assert (await _stored_terrain(db, map_id))["source_dataset_id"] == str(
            datasets["hidden"]
        )
        assert stored["widgets"] == [widget]
