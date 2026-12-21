"""The package objects made from the catalog rows at the snapshot.

The builders make the JSON each package file holds, apply the address rules,
and add the report entries that say what was left out or changed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit


from app.core.url_redaction import (
    UNPARSABLE_URL,
    credential_free_url,
    redact_url_credentials,
)
from app.modules.catalog.authorization import REDACTED_SUMMARY, provenance_within
from app.modules.catalog.maps.icon_slots import visit_icons
from app.modules.workspace.export_request import Catalog, as_group_id, as_uuid
from app.platform.dataset_origin import classify_origin, service_auth_required
from app.platform.storage.raster_relay import is_remote_asset_uri

# Query parameters that select data. A service address keeps its query only
# when every name is one of these, so a signed link with a parameter name
# nobody listed loses its query instead of keeping the signature.
DATA_PARAMETERS = frozenset(
    {
        "service",
        "request",
        "version",
        "layers",
        "typename",
        "typenames",
        "map",
        "f",
        "where",
        "outfields",
        "srs",
        "crs",
        "format",
        "styles",
        "outputformat",
    }
)
# More fields than this and the query goes: a data request needs few.
_MAX_FIELDS = 50
# Named once in every report: none of these leaves the server.
NOT_CARRIED = (
    "saved_searches",
    "audit_log",
    "refresh_history",
    "server_settings",
    "api_keys",
    "share_links",
    "embed_tokens",
)


def _is_address(value: Any) -> bool:
    # Any scheme, wherever it starts: user info can follow a space or s3://.
    return isinstance(value, str) and "://" in value


def service_address(url: str) -> str:
    """A service, data or basemap address with nothing that can hold a credential.

    User info and the fragment always go. The query stays only when every
    parameter name selects data; otherwise the address is cut to scheme,
    host and path.
    """
    cut = credential_free_url(url)
    if cut == UNPARSABLE_URL:
        return cut
    query = urlsplit(url).query
    try:
        # Blank values kept, so a bare name counts as a name.
        pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=_MAX_FIELDS)
    except ValueError:
        return cut
    names = {name.lower() for name, _ in pairs}
    if query and names and names <= DATA_PARAMETERS:
        kept = f"{cut}?{query}"
        if redact_url_credentials(kept) == kept:
            return kept
    return cut


def author_address(url: str) -> str:
    """An address an author wrote for viewers: as written, unless it holds a credential."""
    return url if redact_url_credentials(url) == url else credential_free_url(url)


@dataclass
class Report:
    """The report's entries, in the order they were found."""

    entries: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        kind: str,
        id_: Any,
        name: str | None,
        code: str,
        *,
        field_: str | None = None,
        count: int | None = None,
    ) -> None:
        self.entries.append(
            {
                "kind": kind,
                "id": None if id_ is None else str(id_),
                "name": name or "",
                # A JSON pointer into deep author JSON can outgrow the field.
                "field": None if field_ is None else field_[:200],
                "code": code,
                "count": count,
            }
        )


class _Addresses:
    """Applies the address rules to one object and reports each change."""

    def __init__(self, report: Report, kind: str, id_: Any, name: str):
        self.report, self.kind, self.id, self.name = report, kind, id_, name

    def service(self, value: Any, where: str) -> Any:
        if not _is_address(value):
            return value
        cut = service_address(value)
        if cut != value:
            self.report.add(
                self.kind, self.id, self.name, "address_shortened", field_=where
            )
        return cut

    def services_in(self, value: Any, where: str) -> Any:
        return self._walk(value, where, self.service)

    def authored_in(self, value: Any, where: str) -> Any:
        def rule(text_: Any, at: str) -> Any:
            if not _is_address(text_):
                return text_
            cut = author_address(text_)
            if cut != text_:
                self.report.add(
                    self.kind, self.id, self.name, "address_shortened", field_=at
                )
            return cut

        return self._walk(value, where, rule)

    def _walk(self, value: Any, where: str, rule: Any) -> Any:
        if isinstance(value, dict):
            return {k: self._walk(v, f"{where}/{k}", rule) for k, v in value.items()}
        if isinstance(value, list):
            return [self._walk(v, f"{where}/{i}", rule) for i, v in enumerate(value)]
        return rule(value, where)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class Builder:
    """Makes package objects from a ``Catalog`` once tables and files are written."""

    def __init__(self, catalog: Catalog, instance_id: uuid.UUID, report: Report):
        self.catalog = catalog
        self.instance = str(instance_id)
        self.report = report
        self.used_users: set[uuid.UUID] = set()
        self.used_groups: set[uuid.UUID] = set()

    def owner(self, user_id: Any) -> str | None:
        if user_id is None or user_id not in self.catalog.users:
            return None
        self.used_users.add(user_id)
        return f"u:{user_id}"

    def username(self, user_id: Any) -> str | None:
        row = self.catalog.users.get(user_id)
        return None if row is None else row["username"]

    def lineage(self, object_id: Any) -> list[dict[str, str]]:
        item = self.catalog.items.get(object_id)
        earlier = []
        if item is not None and isinstance(item["lineage"], dict):
            earlier = [
                {"instance_id": str(e["instance_id"]), "id": str(e["id"])}
                for e in item["lineage"].get("entries") or ()
                if isinstance(e, dict)
            ]
        return [*earlier, {"instance_id": self.instance, "id": str(object_id)}]

    def authorship(self, object_id: Any, row: Any, **dates: Any) -> dict[str, Any]:
        item = self.catalog.items.get(object_id)
        if item is not None and isinstance(item["authorship"], dict):
            keys = (
                "created_by",
                "updated_by",
                "created_at",
                "updated_at",
                "published_at",
            )
            return {key: item["authorship"].get(key) for key in keys}
        return {
            "created_by": self.username(row.get("created_by")),
            "updated_by": self.username(row.get("updated_by")),
            "created_at": _iso(dates.get("created_at")),
            "updated_at": _iso(dates.get("updated_at")),
            "published_at": _iso(dates.get("published_at")),
        }

    def intended(
        self,
        object_id: Any,
        *,
        visibility: str,
        updated_at: datetime | None,
        record_status: str | None = None,
        groups: list[Any] = (),  # type: ignore[assignment]
        roles: list[str] = (),  # type: ignore[assignment]
    ) -> dict[str, Any]:
        item = self.catalog.items.get(object_id)
        if (
            item is not None
            and visibility == "private"
            and _same_stamp(item, updated_at)
        ):
            # Nobody has decided about it since the import made it.
            intended = dict(item["intended"] or {})
            group_ids = [as_group_id(g) for g in intended.get("groups") or ()]
        else:
            intended = {
                "visibility": visibility,
                "record_status": record_status,
                "roles": sorted(roles),
            }
            group_ids = list(groups)
        kept = [g for g in group_ids if g in self.catalog.groups]
        self.used_groups.update(kept)
        intended["groups"] = sorted(f"g:{g}" for g in kept)
        return intended


def _same_stamp(item: Any, updated_at: datetime | None) -> bool:
    stamp = item["target_stamp"]
    if not isinstance(stamp, dict) or updated_at is None:
        return False
    try:
        return datetime.fromisoformat(str(stamp.get("updated_at"))) == updated_at
    except ValueError:
        return False


def icon_slugs(
    layout: dict, paint: dict, style_config: dict | None, label_config: dict | None
) -> set[str]:
    """Labels name columns and text styles only."""
    return visit_icons(layout, paint, style_config)


def _raster_facts(raster: Any, remote_url: str | None) -> dict[str, Any]:
    return {
        "is_dem": bool(raster["is_dem"]),
        "remote_url": remote_url,
        "width": raster["width"],
        "height": raster["height"],
        "band_count": raster["band_count"],
        "data_type": raster["dtype"],
        "nodata": None if raster["nodata"] is None else str(raster["nodata"]),
        "epsg": raster["epsg"],
        "band_info": raster["band_info"],
    }


def mosaic_outdated(raster: Any, members: list[Any], rasters: dict) -> bool:
    """Whether the mosaic was built from other files than its members hold now."""
    built = raster["built_from"] if raster is not None else None
    if not isinstance(built, dict) or set(built) != {str(m) for m in members}:
        return True
    return any(
        built[str(member)] != (rasters.get(member) or {}).get("asset_uri")
        for member in members
    )


class Objects(Builder):
    """The builders for each kind of package object."""

    def dataset(
        self,
        row: Any,
        *,
        table: dict[str, Any] | None,
        files: dict[str, Any],
        member_rasters: dict[Any, Any],
    ) -> dict[str, Any]:
        cat, dataset_id, title = self.catalog, row["id"], row["title"]
        addresses = _Addresses(self.report, "dataset", dataset_id, title)
        record_id = row["record_id"]
        raster = cat.rasters.get(dataset_id)
        kind = row["record_type"]
        mosaic = raster_facts = None
        if kind == "vrt_dataset":
            members = [m["source_dataset_id"] for m in cat.members.get(dataset_id, ())]
            outdated = mosaic_outdated(raster, members, member_rasters)
            if outdated:
                self.report.add("dataset", dataset_id, title, "mosaic_outdated")
            for member in members:
                if member not in cat.scope.datasets:
                    self.report.add("dataset", member, None, "outside_selection")
            mosaic = {
                "vrt_type": (raster or {}).get("vrt_type") or "mosaic",
                "resolution_strategy": (raster or {}).get("resolution_strategy")
                or "finest",
                "members": [str(m) for m in members],
                "outdated": outdated,
            }
            raster_facts = None if raster is None else _raster_facts(raster, None)
        elif kind == "raster_dataset" and raster is not None:
            remote = files.get("remote_url")
            raster_facts = _raster_facts(
                raster,
                None
                if remote is None
                else addresses.service(remote, "/raster/remote_url"),
            )
        if service_auth_required(row["ref"]):
            self.report.add("dataset", dataset_id, title, "auth_required")
        if row["retention_column"] is not None:
            self.report.add(
                "dataset",
                dataset_id,
                title,
                "retention_rule",
                field_=row["retention_column"],
                count=row["retention_days"],
            )
        if cat.receipts.get(dataset_id):
            self.report.add(
                "dataset",
                dataset_id,
                title,
                "feature_receipts",
                count=cat.receipts[dataset_id],
            )
        updated_at = row["updated_at"]
        return {
            "id": str(dataset_id),
            "record_id": str(record_id),
            "kind": kind,
            "owner": self.owner(row["created_by"]),
            "record": self._record(row, addresses),
            "table": table,
            "attributes": [
                {
                    "field": a["field_name"],
                    "title": a["title"],
                    "description": a["description"],
                    "units": a["units"],
                    "domain_type": a["domain_type"],
                    "semantic_role": a["semantic_role"],
                    "example_values": a["example_values"],
                    "value_labels": a["value_labels"],
                    "user_modified_fields": list(a["user_modified_fields"] or ()),
                }
                for a in cat.children["attribute_metadata"].get(dataset_id, ())
            ],
            "serving": {
                "tile_columns": row["tile_columns"],
                "tile_cache_ttl": row["tile_cache_ttl"],
                "quality_statement": row["quality_statement"],
                "original_srid": row["original_srid"],
                "source_format": row["source_format"],
                "retention": None
                if row["retention_column"] is None
                else {"column": row["retention_column"], "days": row["retention_days"]},
            },
            "origin": {
                "source_url": addresses.service(
                    row["source_url"], "/origin/source_url"
                ),
                "kind": classify_origin(row["source_format"], kind),
                "filename": row["source_filename"],
                "ref": addresses.services_in(row["ref"], "/origin/ref"),
            },
            "files": {
                "data": files.get("data"),
                "original": files.get("original"),
                "original_verified": bool(files.get("original_verified")),
            },
            "mosaic": mosaic,
            "raster": raster_facts,
            "intended": self.intended(
                dataset_id,
                visibility=row["visibility"],
                updated_at=updated_at,
                record_status=row["record_status"],
                groups=cat.grants["dataset"].get(dataset_id, []),
                roles=cat.roles.get(dataset_id, []),
            ),
            "authorship": self.authorship(
                dataset_id,
                row,
                created_at=row["created_at"],
                updated_at=updated_at,
                published_at=row["published_at"],
            ),
            "manifest_key": cat.manifest_keys.get(dataset_id),
            "lineage": self.lineage(dataset_id),
        }

    def _record(self, row: Any, addresses: _Addresses) -> dict[str, Any]:
        children = self.catalog.children
        record_id = row["record_id"]
        distributions = children["record_distributions"].get(record_id, ())
        raster = self.catalog.rasters.get(row["id"])
        # Raster publication writes a download for the managed key without
        # setting auto_generated. Keep separately authored HTTP mirrors.
        if raster is not None and not is_remote_asset_uri(raster["asset_uri"]):
            distributions = [
                d
                for d in distributions
                if not (
                    d["distribution_type"] == "download"
                    and d["format"] in {"geotiff", "vrt"}
                    and d["url"] == raster["asset_uri"]
                )
            ]
        derived_from, dropped = provenance_within(
            row["derived_from"],
            lambda value: as_uuid(value) in self.catalog.scope.datasets,
        )
        summary = row["lineage_summary"]
        if dropped:
            if summary is not None:
                # The generated sentence names the datasets by title.
                summary = REDACTED_SUMMARY
            addresses.report.add(
                addresses.kind,
                addresses.id,
                addresses.name,
                "derived_from_left_out",
                field_="derived_from",
            )
        return {
            "title": row["title"],
            "summary": row["summary"],
            "license": row["license"],
            "attribution": row["attribution"],
            "source_organization": row["source_organization"],
            "owner_org": row["owner_org"],
            "language": row["language"],
            "temporal_start": _iso(row["temporal_start"]),
            "temporal_end": _iso(row["temporal_end"]),
            "lineage_summary": summary,
            "update_frequency": row["update_frequency"],
            "usage_constraints": row["usage_constraints"],
            "access_constraints": row["access_constraints"],
            "theme_category": row["theme_category"],
            "sensitivity_classification": row["sensitivity_classification"],
            "contacts": [
                {
                    key: c[key]
                    for key in (
                        "role",
                        "name",
                        "email",
                        "organization",
                        "phone",
                        "extra_json",
                        "sort_order",
                    )
                }
                for c in children["record_contacts"].get(record_id, ())
            ],
            "keywords": [
                {
                    "keyword": k["keyword"],
                    "vocabulary_uri": addresses.authored_in(
                        k["vocabulary_uri"], f"/record/keywords/{i}/vocabulary_uri"
                    ),
                    "keyword_type": k["keyword_type"],
                }
                for i, k in enumerate(children["record_keywords"].get(record_id, ()))
            ],
            "translations": [
                {
                    "language": t["language"],
                    "title": t["title"],
                    "summary": t["summary"],
                }
                for t in children["record_translations"].get(record_id, ())
            ],
            "distributions": [
                {
                    "distribution_type": d["distribution_type"],
                    "format": d["format"],
                    "url": addresses.service(
                        d["url"], f"/record/distributions/{i}/url"
                    ),
                    "title": d["title"],
                    "description": d["description"],
                    "protocol": d["protocol"],
                    "media_type": d["media_type"],
                    "is_primary": d["is_primary"],
                }
                for i, d in enumerate(distributions)
            ],
            "derived_from": derived_from,
        }

    def map(self, row: Any, icons: dict[str, Any]) -> dict[str, Any]:
        cat, map_id = self.catalog, row["id"]
        addresses = _Addresses(self.report, "map", map_id, row["name"])
        entry = next(
            (b for b in cat.basemaps if b.get("id") == row["basemap_style"]), None
        )
        style = row["basemap_style"]
        if entry is None:
            style = addresses.service(style, "/basemap/basemap_style")
        terrain = row["terrain_config"]
        source = terrain.get("source_dataset_id") if isinstance(terrain, dict) else None
        if source is not None and as_uuid(source) not in cat.scope.datasets:
            self.report.add(
                "dataset", as_uuid(source), None, "outside_selection", field_="terrain"
            )
        layers = []
        for layer in cat.layers.get(map_id, ()):
            if layer["dataset_id"] in cat.scope.datasets:
                layers.append(self._layer(layer, addresses, icons))
            else:
                self.report.add("layer", layer["id"], None, "outside_selection")
        return {
            "id": str(map_id),
            "owner": self.owner(row["created_by"]),
            "name": row["name"],
            "description": row["description"],
            "notes": row["notes"],
            "camera": {
                "center_lng": row["center_lng"],
                "center_lat": row["center_lat"],
                "zoom": row["zoom"],
                "bearing": row["bearing"],
                "pitch": row["pitch"],
            },
            "basemap": {
                "basemap_style": style,
                "config": addresses.services_in(
                    row["basemap_config"], "/basemap/config"
                ),
                "show_labels": row["show_basemap_labels"],
                "entry": None
                if entry is None
                else {
                    "id": entry["id"],
                    "name": str(entry.get("label") or ""),
                    "url": addresses.service(
                        str(entry.get("url") or ""), "/basemap/entry/url"
                    ),
                },
            },
            "plugins": row["plugins"],
            "legend_title": row["legend_title"],
            "terrain": addresses.authored_in(terrain, "/terrain"),
            "dashboard": addresses.authored_in(row["dashboard_config"], "/dashboard"),
            "bookmarks": addresses.authored_in(row["bookmarks"], "/bookmarks"),
            "show_attribute_table": row["show_attribute_table"],
            "forked_from": None
            if row["forked_from"] is None
            else str(row["forked_from"]),
            "layers": layers,
            "intended": self.intended(
                map_id,
                visibility=row["visibility"],
                updated_at=row["updated_at"],
                groups=cat.grants["map"].get(map_id, []),
            ),
            "authorship": self.authorship(
                map_id, row, created_at=row["created_at"], updated_at=row["updated_at"]
            ),
            "manifest_key": row["manifest_key"],
            "lineage": self.lineage(map_id),
        }

    def _layer(
        self, layer: Any, addresses: _Addresses, icons: dict[str, Any]
    ) -> dict[str, Any]:
        where = f"/layers/{layer['id']}"
        slugs = icon_slugs(
            layer["layout"],
            layer["paint"],
            layer["style_config"],
            layer["label_config"],
        )
        used = sorted(str(icons[slug]["id"]) for slug in slugs if slug in icons)
        return {
            "id": str(layer["id"]),
            "dataset_id": str(layer["dataset_id"]),
            "sort_order": layer["sort_order"],
            "visible": layer["visible"],
            "opacity": layer["opacity"],
            "layer_type": layer["layer_type"],
            "display_name": layer["display_name"],
            "paint": addresses.authored_in(layer["paint"], f"{where}/paint"),
            "layout": addresses.authored_in(layer["layout"], f"{where}/layout"),
            "filter": layer["filter"],
            "label_config": addresses.authored_in(
                layer["label_config"], f"{where}/label_config"
            ),
            "popup_config": addresses.authored_in(
                layer["popup_config"], f"{where}/popup_config"
            ),
            "style_config": addresses.authored_in(
                layer["style_config"], f"{where}/style_config"
            ),
            "show_in_legend": layer["show_in_legend"],
            "icon_ids": used,
            "manifest_key": layer["manifest_key"],
        }

    def story(self, row: Any, image_paths: dict[Any, str]) -> dict[str, Any]:
        cat, story_id = self.catalog, row["id"]
        addresses = _Addresses(self.report, "story", story_id, row["title"])
        draft = addresses.authored_in(row["draft"], "/draft")
        published = None
        if row["published"] is not None and row["published"] != row["draft"]:
            published = addresses.authored_in(row["published"], "/published")
            self.report.add("story", story_id, row["title"], "published_differs")
        for document in (row["draft"], row["published"]):
            for map_id in _scene_maps(document):
                if as_uuid(map_id) not in cat.scope.maps:
                    self.report.add(
                        "map", as_uuid(map_id) or None, None, "outside_selection"
                    )
        return {
            "id": str(story_id),
            "owner": self.owner(row["created_by"]),
            "title": row["title"],
            "summary": row["summary"],
            "draft": draft,
            "cover_image_id": None
            if row["cover_asset_id"] is None
            else str(row["cover_asset_id"]),
            "images": [
                {
                    "id": str(image["id"]),
                    "file": image_paths[image["id"]],
                    "width": image["width"],
                    "height": image["height"],
                }
                for image in cat.images.get(story_id, ())
            ],
            "published": published,
            "intended": self.intended(
                story_id,
                visibility=row["visibility"],
                updated_at=row["updated_at"],
                groups=cat.grants["story"].get(story_id, []),
            ),
            "authorship": self.authorship(
                story_id,
                row,
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                published_at=row["published_at"],
            ),
            "lineage": self.lineage(story_id),
        }

    def _collection_members(
        self,
        collection_id: uuid.UUID,
        name: str,
        members: list[uuid.UUID | None],
        *,
        total: int | None = None,
    ) -> list[str]:
        kept = [str(m) for m in members if m in self.catalog.scope.datasets]
        omitted = (len(members) if total is None else total) - len(kept)
        if omitted:
            # Naming omitted members would reveal private datasets.
            self.report.add(
                "collection",
                collection_id,
                name,
                "members_left_out",
                count=omitted,
            )
        return kept

    def collections(self) -> list[dict[str, Any]]:
        cat = self.catalog
        result = []
        for row in cat.collections:
            members = [
                m["dataset_id"] for m in cat.collection_members.get(row["id"], ())
            ]
            result.append(
                {
                    "id": str(row["id"]),
                    "name": row["name"],
                    "description": row["description"],
                    "owner": self.owner(row["created_by"]),
                    "members": self._collection_members(
                        row["id"], row["name"], members, total=row["member_count"]
                    ),
                    "authorship": self.authorship(
                        row["id"],
                        row,
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                    ),
                    "lineage": self.lineage(row["id"]),
                }
            )
        for row in cat.held:
            intended = row["intended"]
            members = [as_uuid(m) for m in intended.get("datasets") or ()]
            entries = (
                row["lineage"].get("entries")
                if isinstance(row["lineage"], dict)
                else None
            )
            authorship = (
                row["authorship"] if isinstance(row["authorship"], dict) else {}
            )
            result.append(
                {
                    "id": str(row["target_id"]),
                    "name": row["name"],
                    "description": intended.get("description"),
                    "owner": self.owner(as_uuid(intended.get("owner"))),
                    "members": self._collection_members(
                        row["target_id"], row["name"], members
                    ),
                    "authorship": {
                        key: authorship.get(key)
                        for key in (
                            "created_by",
                            "updated_by",
                            "created_at",
                            "updated_at",
                            "published_at",
                        )
                    },
                    "lineage": [
                        *(
                            {"instance_id": str(e["instance_id"]), "id": str(e["id"])}
                            for e in entries or ()
                        ),
                        {"instance_id": self.instance, "id": str(row["target_id"])},
                    ],
                }
            )
        return result

    def users(self) -> list[dict[str, Any]]:
        return [
            {
                "id": str(user_id),
                "username": self.catalog.users[user_id]["username"],
                "email_hint": self.catalog.users[user_id]["email"],
            }
            for user_id in sorted(self.used_users, key=str)
        ]

    def groups(self) -> list[dict[str, Any]]:
        result = []
        for group_id in sorted(self.used_groups, key=str):
            members = [
                self.owner(user)
                for user in self.catalog.group_members.get(group_id, ())
            ]
            result.append(
                {
                    "id": str(group_id),
                    "name": self.catalog.groups[group_id]["name"],
                    "members": [m for m in members if m is not None],
                }
            )
        return result


def _scene_maps(document: Any) -> list[Any]:
    chapters = document.get("chapters") if isinstance(document, dict) else None
    found = []
    for chapter in chapters if isinstance(chapters, list) else ():
        scene = chapter.get("scene") if isinstance(chapter, dict) else None
        if isinstance(scene, dict) and scene.get("map_id") is not None:
            found.append(scene["map_id"])
    return found


def fixed_lines(report: Report, *, include_originals: bool) -> None:
    """The report's lines for what never leaves the server."""
    for name in NOT_CARRIED:
        report.add("workspace", None, None, "not_carried", field_=name)
    if not include_originals:
        report.add("workspace", None, None, "originals_skipped")
