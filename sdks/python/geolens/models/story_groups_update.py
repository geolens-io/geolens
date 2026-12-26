from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define

from ..types import UNSET, Unset

from ..models.stored_story_visibility import check_stored_story_visibility
from ..models.stored_story_visibility import StoredStoryVisibility
from typing import cast
from typing import Literal
from uuid import UUID

if TYPE_CHECKING:
    from ..models.story_update import StoryUpdate


T = TypeVar("T", bound="StoryGroupsUpdate")


@_attrs_define
class StoryGroupsUpdate:
    """
    Attributes:
        group_ids (list[UUID]): Every group the story is shared with afterwards; an empty list unshares it. An owner may
            add only groups they belong to, and an admin any group.
        confirm (Literal['share_maps'] | None | Unset): Required to go ahead when maps the story uses block some of its
            groups; without it the request answers 409 and lists them. `share_maps` first shares each map marked `can_share`
            with the groups that lack it, which makes a private one restricted. The request is still refused while any other
            map blocks it.
        details (None | StoryUpdate | Unset): Story edits to save in the same transaction as the groups.
        confirmed_map_ids (list[UUID] | None | Unset): The exact set of map IDs reviewed in the 409 response. Required
            with `details` and `confirm` to share maps. If the set changes, the server returns 409 with the current maps and
            saves nothing.
        expected_group_ids (list[UUID] | None | Unset): The groups the caller read, in any order. When set and the item
            is shared with other groups by now, nothing is written and the answer is 409 with `detail.code` `stale_write`.
            Omit it to write unconditionally.
        expected_visibility (None | StoredStoryVisibility | Unset): The visibility the caller read. When set and the
            item has another one by now, nothing is written and the answer is 409 with `detail.code` `stale_write`. An item
            set to private can keep its group list, so send it with `expected_group_ids`.
    """

    group_ids: list[UUID]
    confirm: Literal["share_maps"] | None | Unset = UNSET
    details: None | StoryUpdate | Unset = UNSET
    confirmed_map_ids: list[UUID] | None | Unset = UNSET
    expected_group_ids: list[UUID] | None | Unset = UNSET
    expected_visibility: None | StoredStoryVisibility | Unset = UNSET

    def to_dict(self) -> dict[str, Any]:
        from ..models.story_update import StoryUpdate

        group_ids = []
        for group_ids_item_data in self.group_ids:
            group_ids_item = str(group_ids_item_data)
            group_ids.append(group_ids_item)

        confirm: Literal["share_maps"] | None | Unset
        if isinstance(self.confirm, Unset):
            confirm = UNSET
        else:
            confirm = self.confirm

        details: dict[str, Any] | None | Unset
        if isinstance(self.details, Unset):
            details = UNSET
        elif isinstance(self.details, StoryUpdate):
            details = self.details.to_dict()
        else:
            details = self.details

        confirmed_map_ids: list[str] | None | Unset
        if isinstance(self.confirmed_map_ids, Unset):
            confirmed_map_ids = UNSET
        elif isinstance(self.confirmed_map_ids, list):
            confirmed_map_ids = []
            for confirmed_map_ids_type_0_item_data in self.confirmed_map_ids:
                confirmed_map_ids_type_0_item = str(confirmed_map_ids_type_0_item_data)
                confirmed_map_ids.append(confirmed_map_ids_type_0_item)

        else:
            confirmed_map_ids = self.confirmed_map_ids

        expected_group_ids: list[str] | None | Unset
        if isinstance(self.expected_group_ids, Unset):
            expected_group_ids = UNSET
        elif isinstance(self.expected_group_ids, list):
            expected_group_ids = []
            for expected_group_ids_type_0_item_data in self.expected_group_ids:
                expected_group_ids_type_0_item = str(
                    expected_group_ids_type_0_item_data
                )
                expected_group_ids.append(expected_group_ids_type_0_item)

        else:
            expected_group_ids = self.expected_group_ids

        expected_visibility: None | str | Unset
        if isinstance(self.expected_visibility, Unset):
            expected_visibility = UNSET
        elif isinstance(self.expected_visibility, str):
            expected_visibility = self.expected_visibility
        else:
            expected_visibility = self.expected_visibility

        field_dict: dict[str, Any] = {}

        field_dict.update(
            {
                "group_ids": group_ids,
            }
        )
        if confirm is not UNSET:
            field_dict["confirm"] = confirm
        if details is not UNSET:
            field_dict["details"] = details
        if confirmed_map_ids is not UNSET:
            field_dict["confirmed_map_ids"] = confirmed_map_ids
        if expected_group_ids is not UNSET:
            field_dict["expected_group_ids"] = expected_group_ids
        if expected_visibility is not UNSET:
            field_dict["expected_visibility"] = expected_visibility

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.story_update import StoryUpdate

        d = dict(src_dict)
        group_ids = []
        _group_ids = d.pop("group_ids")
        for group_ids_item_data in _group_ids:
            group_ids_item = UUID(group_ids_item_data)

            group_ids.append(group_ids_item)

        def _parse_confirm(data: object) -> Literal["share_maps"] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            confirm_type_0 = cast(Literal["share_maps"], data)
            if confirm_type_0 != "share_maps":
                raise ValueError(
                    f"confirm_type_0 must match const 'share_maps', got '{confirm_type_0}'"
                )
            return confirm_type_0
            return cast(Literal["share_maps"] | None | Unset, data)

        confirm = _parse_confirm(d.pop("confirm", UNSET))

        def _parse_details(data: object) -> None | StoryUpdate | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                details_type_0 = StoryUpdate.from_dict(data)

                return details_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | StoryUpdate | Unset, data)

        details = _parse_details(d.pop("details", UNSET))

        def _parse_confirmed_map_ids(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                confirmed_map_ids_type_0 = []
                _confirmed_map_ids_type_0 = data
                for confirmed_map_ids_type_0_item_data in _confirmed_map_ids_type_0:
                    confirmed_map_ids_type_0_item = UUID(
                        confirmed_map_ids_type_0_item_data
                    )

                    confirmed_map_ids_type_0.append(confirmed_map_ids_type_0_item)

                return confirmed_map_ids_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        confirmed_map_ids = _parse_confirmed_map_ids(d.pop("confirmed_map_ids", UNSET))

        def _parse_expected_group_ids(data: object) -> list[UUID] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                expected_group_ids_type_0 = []
                _expected_group_ids_type_0 = data
                for expected_group_ids_type_0_item_data in _expected_group_ids_type_0:
                    expected_group_ids_type_0_item = UUID(
                        expected_group_ids_type_0_item_data
                    )

                    expected_group_ids_type_0.append(expected_group_ids_type_0_item)

                return expected_group_ids_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(list[UUID] | None | Unset, data)

        expected_group_ids = _parse_expected_group_ids(
            d.pop("expected_group_ids", UNSET)
        )

        def _parse_expected_visibility(
            data: object,
        ) -> None | StoredStoryVisibility | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                expected_visibility_type_0 = check_stored_story_visibility(data)

                return expected_visibility_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | StoredStoryVisibility | Unset, data)

        expected_visibility = _parse_expected_visibility(
            d.pop("expected_visibility", UNSET)
        )

        story_groups_update = cls(
            group_ids=group_ids,
            confirm=confirm,
            details=details,
            confirmed_map_ids=confirmed_map_ids,
            expected_group_ids=expected_group_ids,
            expected_visibility=expected_visibility,
        )

        return story_groups_update
