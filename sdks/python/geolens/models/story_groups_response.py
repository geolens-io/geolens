from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.stored_story_visibility import check_stored_story_visibility
from ..models.stored_story_visibility import StoredStoryVisibility
from typing import cast
from uuid import UUID

if TYPE_CHECKING:
    from ..models.group_ref import GroupRef
    from ..models.story_hidden_dataset import StoryHiddenDataset
    from ..models.story_response import StoryResponse


T = TypeVar("T", bound="StoryGroupsResponse")


@_attrs_define
class StoryGroupsResponse:
    """
    Attributes:
        visibility (StoredStoryVisibility): A story's visibility as stored. A private story shared with groups is
            ``restricted``: its groups' members read it too.
        groups (list[GroupRef]): The sharing groups the story is shared with, by name.
        shared_map_ids (list[UUID] | Unset): Maps this request shared with the story's new groups.
        hidden_datasets (list[StoryHiddenDataset] | Unset): Datasets in the story's maps that some of its new groups
            can't read, so their layers stay hidden from those groups. Lists only datasets the caller can read, and nothing
            while the story is internal or public.
        story (None | StoryResponse | Unset): The updated story when the request included details.
    """

    visibility: StoredStoryVisibility
    groups: list[GroupRef]
    shared_map_ids: list[UUID] | Unset = UNSET
    hidden_datasets: list[StoryHiddenDataset] | Unset = UNSET
    story: None | StoryResponse | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.story_response import StoryResponse

        visibility: str = self.visibility

        groups = []
        for groups_item_data in self.groups:
            groups_item = groups_item_data.to_dict()
            groups.append(groups_item)

        shared_map_ids: list[str] | Unset = UNSET
        if not isinstance(self.shared_map_ids, Unset):
            shared_map_ids = []
            for shared_map_ids_item_data in self.shared_map_ids:
                shared_map_ids_item = str(shared_map_ids_item_data)
                shared_map_ids.append(shared_map_ids_item)

        hidden_datasets: list[dict[str, Any]] | Unset = UNSET
        if not isinstance(self.hidden_datasets, Unset):
            hidden_datasets = []
            for hidden_datasets_item_data in self.hidden_datasets:
                hidden_datasets_item = hidden_datasets_item_data.to_dict()
                hidden_datasets.append(hidden_datasets_item)

        story: dict[str, Any] | None | Unset
        if isinstance(self.story, Unset):
            story = UNSET
        elif isinstance(self.story, StoryResponse):
            story = self.story.to_dict()
        else:
            story = self.story

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "visibility": visibility,
                "groups": groups,
            }
        )
        if shared_map_ids is not UNSET:
            field_dict["shared_map_ids"] = shared_map_ids
        if hidden_datasets is not UNSET:
            field_dict["hidden_datasets"] = hidden_datasets
        if story is not UNSET:
            field_dict["story"] = story

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.group_ref import GroupRef
        from ..models.story_hidden_dataset import StoryHiddenDataset
        from ..models.story_response import StoryResponse

        d = dict(src_dict)
        visibility = check_stored_story_visibility(d.pop("visibility"))

        groups = []
        _groups = d.pop("groups")
        for groups_item_data in _groups:
            groups_item = GroupRef.from_dict(groups_item_data)

            groups.append(groups_item)

        _shared_map_ids = d.pop("shared_map_ids", UNSET)
        shared_map_ids: list[UUID] | Unset = UNSET
        if _shared_map_ids is not UNSET:
            shared_map_ids = []
            for shared_map_ids_item_data in _shared_map_ids:
                shared_map_ids_item = UUID(shared_map_ids_item_data)

                shared_map_ids.append(shared_map_ids_item)

        _hidden_datasets = d.pop("hidden_datasets", UNSET)
        hidden_datasets: list[StoryHiddenDataset] | Unset = UNSET
        if _hidden_datasets is not UNSET:
            hidden_datasets = []
            for hidden_datasets_item_data in _hidden_datasets:
                hidden_datasets_item = StoryHiddenDataset.from_dict(
                    hidden_datasets_item_data
                )

                hidden_datasets.append(hidden_datasets_item)

        def _parse_story(data: object) -> None | StoryResponse | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                story_type_0 = StoryResponse.from_dict(data)

                return story_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | StoryResponse | Unset, data)

        story = _parse_story(d.pop("story", UNSET))

        story_groups_response = cls(
            visibility=visibility,
            groups=groups,
            shared_map_ids=shared_map_ids,
            hidden_datasets=hidden_datasets,
            story=story,
        )

        story_groups_response.additional_properties = d
        return story_groups_response

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
