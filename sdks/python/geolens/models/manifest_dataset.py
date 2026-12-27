from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define

from ..types import UNSET, Unset

from ..models.manifest_dataset_visibility_type_0 import (
    check_manifest_dataset_visibility_type_0,
)
from ..models.manifest_dataset_visibility_type_0 import ManifestDatasetVisibilityType0
from typing import cast
from uuid import UUID

if TYPE_CHECKING:
    from ..models.manifest_attribute import ManifestAttribute
    from ..models.manifest_collection_ref import ManifestCollectionRef
    from ..models.manifest_metadata import ManifestMetadata
    from ..models.manifest_publication import ManifestPublication
    from ..models.manifest_source import ManifestSource


T = TypeVar("T", bound="ManifestDataset")


@_attrs_define
class ManifestDataset:
    """
    Attributes:
        key (str): Stable dataset identity key used for idempotent apply operations.
        title (str):
        sources (list[ManifestSource]): The dataset's one source. Publishing it unchanged doesn't import it again. In
            version 2, info A053 then says that GeoLens kept data changed there since the last publish. When a publish
            replaces such data, A053 is a warning.
        publication (ManifestPublication | None | Unset): The workflow status to set. Required in version 1 and on a
            version 2 create, which is refused with error A021 without it. Omitted on a version 2 update, the dataset keeps
            its current status, with info A022.
        description (None | str | Unset):
        metadata (ManifestMetadata | None | Unset):
        visibility (ManifestDatasetVisibilityType0 | None | Unset): Who can see the dataset. Version 2 only. Omitted on
            create the dataset is private; omitted on update the current level is kept. Publishing an unchanged entry again
            sets the level back to this one. If the dataset's data was changed in GeoLens since the last publish, it only
            lowers the level, and warning A053 says when a lower one was kept.
        collection (ManifestCollectionRef | None | Unset): Collection to add the dataset to. Version 2 only. Adding
            needs the manage_collections permission and ownership of the collection; otherwise the entry carries warning
            A033.
        attributes (list[ManifestAttribute] | None | Unset): Per-column title, description and units, by column name in
            the uploaded file. Version 2 only. A null field keeps the stored text; a name matching no column is warning
            A092.
        groups (list[UUID] | None | Unset): Version 2 only. Share with exactly these groups, by id from
            `capabilities.me.groups`; omitted keeps the current groups, and an empty list removes them all. A dataset's new
            data is never published while a group outside the list still has it shared: if such a group can't be removed,
            the entry or its job fails and the dataset keeps its data and groups. A private item with groups is restricted:
            its owner, admins and the groups' members read it. A group that doesn't exist, or that the caller isn't a member
            of (an admin may use any), is left off with warning A058 and the publish goes ahead. A publish key can't add
            groups to an existing private or restricted item, which is warning A056 and keeps the item's groups; an item
            that would then keep a group the list leaves out is refused with error A056. Publishing an unchanged entry again
            puts the dataset's sharing back to the visibility and groups it names, and answers `update` if that changed
            anything. If the dataset's data was changed in GeoLens since the last publish, it only takes access away: a
            missing group isn't added back, which is warning A053. When the sharing can't be put back, for example because a
            shared map needs it, the entry answers `skip` with the reason as a warning (A056 or A020). While another change
            holds the dataset it answers `dataset_busy`; apply it again.
        create_only (bool | Unset): Version 2 only. When true, refuse this entry with A050 if its key is already in use,
            even by an identical or pending publish. Defaults to false. Requires the publish_create_only capability.
    """

    key: str
    title: str
    sources: list[ManifestSource]
    publication: ManifestPublication | None | Unset = UNSET
    description: None | str | Unset = UNSET
    metadata: ManifestMetadata | None | Unset = UNSET
    visibility: ManifestDatasetVisibilityType0 | None | Unset = UNSET
    collection: ManifestCollectionRef | None | Unset = UNSET
    attributes: list[ManifestAttribute] | None | Unset = UNSET
    groups: list[UUID] | None | Unset = UNSET
    create_only: bool | Unset = UNSET

    def to_dict(self) -> dict[str, Any]:
        from ..models.manifest_collection_ref import ManifestCollectionRef
        from ..models.manifest_metadata import ManifestMetadata
        from ..models.manifest_publication import ManifestPublication

        key = self.key

        title = self.title

        sources = []
        for sources_item_data in self.sources:
            sources_item = sources_item_data.to_dict()
            sources.append(sources_item)

        publication: dict[str, Any] | None | Unset
        if isinstance(self.publication, Unset):
            publication = UNSET
        elif isinstance(self.publication, ManifestPublication):
            publication = self.publication.to_dict()
        else:
            publication = self.publication

        description: None | str | Unset
        if isinstance(self.description, Unset):
            description = UNSET
        else:
            description = self.description

        metadata: dict[str, Any] | None | Unset
        if isinstance(self.metadata, Unset):
            metadata = UNSET
        elif isinstance(self.metadata, ManifestMetadata):
            metadata = self.metadata.to_dict()
        else:
            metadata = self.metadata

        visibility: None | str | Unset
        if isinstance(self.visibility, Unset):
            visibility = UNSET
        elif isinstance(self.visibility, str):
            visibility = self.visibility
        else:
            visibility = self.visibility

        collection: dict[str, Any] | None | Unset
        if isinstance(self.collection, Unset):
            collection = UNSET
        elif isinstance(self.collection, ManifestCollectionRef):
            collection = self.collection.to_dict()
        else:
            collection = self.collection

        attributes: list[dict[str, Any]] | None | Unset
        if isinstance(self.attributes, Unset):
            attributes = UNSET
        elif isinstance(self.attributes, list):
            attributes = []
            for attributes_type_0_item_data in self.attributes:
                attributes_type_0_item = attributes_type_0_item_data.to_dict()
                attributes.append(attributes_type_0_item)

        else:
            attributes = self.attributes

        groups: list[str] | None | Unset
        if isinstance(self.groups, Unset):
            groups = UNSET
        elif isinstance(self.groups, list):
            groups = []
            for groups_type_0_item_data in self.groups:
                groups_type_0_item = str(groups_type_0_item_data)
                groups.append(groups_type_0_item)

        else:
            groups = self.groups

        create_only = self.create_only

        field_dict: dict[str, Any] = {}

        field_dict.update(
            {
                "key": key,
                "title": title,
                "sources": sources,
            }
        )
        if publication is not UNSET:
            field_dict["publication"] = publication
        if description is not UNSET:
            field_dict["description"] = description
        if metadata is not UNSET:
            field_dict["metadata"] = metadata
        if visibility is not UNSET:
            field_dict["visibility"] = visibility
        if collection is not UNSET:
            field_dict["collection"] = collection
        if attributes is not UNSET:
            field_dict["attributes"] = attributes
        if groups is not UNSET:
            field_dict["groups"] = groups
        if create_only is not UNSET:
            field_dict["create_only"] = create_only

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.manifest_attribute import ManifestAttribute
        from ..models.manifest_collection_ref import ManifestCollectionRef
        from ..models.manifest_metadata import ManifestMetadata
        from ..models.manifest_publication import ManifestPublication
        from ..models.manifest_source import ManifestSource

        d = dict(src_dict)
        key = d.pop("key")

        title = d.pop("title")

        sources = []
        _sources = d.pop("sources")
        for sources_item_data in _sources:
            sources_item = ManifestSource.from_dict(sources_item_data)

            sources.append(sources_item)

        def _parse_publication(data: object) -> ManifestPublication | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                publication_type_0 = ManifestPublication.from_dict(data)

                return publication_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ManifestPublication | None | Unset, data)

        publication = _parse_publication(d.pop("publication", UNSET))

        def _parse_description(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        description = _parse_description(d.pop("description", UNSET))

        def _parse_metadata(data: object) -> ManifestMetadata | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                metadata_type_0 = ManifestMetadata.from_dict(data)

                return metadata_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ManifestMetadata | None | Unset, data)

        metadata = _parse_metadata(d.pop("metadata", UNSET))

        def _parse_visibility(
            data: object,
        ) -> ManifestDatasetVisibilityType0 | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                visibility_type_0 = check_manifest_dataset_visibility_type_0(data)

                return visibility_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ManifestDatasetVisibilityType0 | None | Unset, data)

        visibility = _parse_visibility(d.pop("visibility", UNSET))

        def _parse_collection(data: object) -> ManifestCollectionRef | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                collection_type_0 = ManifestCollectionRef.from_dict(data)

                return collection_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(ManifestCollectionRef | None | Unset, data)

        collection = _parse_collection(d.pop("collection", UNSET))

        def _parse_attributes(data: object) -> list[ManifestAttribute] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                attributes_type_0 = []
                _attributes_type_0 = data
                for attributes_type_0_item_data in _attributes_type_0:
                    attributes_type_0_item = ManifestAttribute.from_dict(
                        attributes_type_0_item_data
                    )

                    attributes_type_0.append(attributes_type_0_item)

                return attributes_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[ManifestAttribute] | None | Unset, data)

        attributes = _parse_attributes(d.pop("attributes", UNSET))

        def _parse_groups(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                groups_type_0 = []
                _groups_type_0 = data
                for groups_type_0_item_data in _groups_type_0:
                    groups_type_0_item = UUID(groups_type_0_item_data)

                    groups_type_0.append(groups_type_0_item)

                return groups_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        groups = _parse_groups(d.pop("groups", UNSET))

        create_only = d.pop("create_only", UNSET)

        manifest_dataset = cls(
            key=key,
            title=title,
            sources=sources,
            publication=publication,
            description=description,
            metadata=metadata,
            visibility=visibility,
            collection=collection,
            attributes=attributes,
            groups=groups,
            create_only=create_only,
        )

        return manifest_dataset
