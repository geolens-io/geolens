from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, TYPE_CHECKING

from attrs import define as _attrs_define
from attrs import field as _attrs_field


from typing import cast

if TYPE_CHECKING:
    from ..models.problem_field_error_ctx import ProblemFieldErrorCtx


T = TypeVar("T", bound="ProblemFieldError")


@_attrs_define
class ProblemFieldError:
    """
    Attributes:
        loc (list[int | str]): Where the problem is: the request part (`body`, `query`, `path`, `header` or `cookie`),
            then the declared parameter, field names and list indexes. The path stops before any part the schema doesn't
            name, such as a dictionary key or an unexpected field.
        type_ (str): The pydantic error type, such as `missing` or `string_too_short`.
        ctx (ProblemFieldErrorCtx): The declared limit the value broke, such as `min_length` or `ge`. Empty when the
            error has none. Never holds the submitted value.
    """

    loc: list[int | str]
    type_: str
    ctx: ProblemFieldErrorCtx
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        loc = []
        for loc_item_data in self.loc:
            loc_item: int | str
            loc_item = loc_item_data
            loc.append(loc_item)

        type_ = self.type_

        ctx = self.ctx.to_dict()

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "loc": loc,
                "type": type_,
                "ctx": ctx,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.problem_field_error_ctx import ProblemFieldErrorCtx

        d = dict(src_dict)
        loc = []
        _loc = d.pop("loc")
        for loc_item_data in _loc:

            def _parse_loc_item(data: object) -> int | str:
                return cast(int | str, data)

            loc_item = _parse_loc_item(loc_item_data)

            loc.append(loc_item)

        type_ = d.pop("type")

        ctx = ProblemFieldErrorCtx.from_dict(d.pop("ctx"))

        problem_field_error = cls(
            loc=loc,
            type_=type_,
            ctx=ctx,
        )

        problem_field_error.additional_properties = d
        return problem_field_error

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
