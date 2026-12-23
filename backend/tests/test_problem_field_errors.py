"""A 422 problem document lists each failed field without echoing what the caller sent."""

from __future__ import annotations

from typing import Annotated

import pytest
from fastapi import Body, Depends, FastAPI, Query
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field, RootModel

from app.api.query_guard import refuse_nul_in_query
from app.standards.ogc.errors import ProblemDetail, register_error_handlers
from app.standards.ogc.field_errors import MAX_FIELD_ERRORS

SECRET = "hunter2-very-secret"


class Limits(BaseModel):
    max_rows: int = Field(ge=1, le=1000)


class CreateUser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3)
    password: str = Field(min_length=12)
    role: str = Field(pattern=r"^(admin|viewer)$")
    limits: Limits | None = None
    labels: dict[str, Annotated[str, Field(max_length=4)]] = {}
    tags: list[Annotated[str, Field(max_length=4)]] = []
    codes: list[int] = Field(default=[], max_length=2)


def _app() -> FastAPI:
    app = FastAPI()

    @app.post("/api/users")
    async def create_user(body: CreateUser) -> dict:
        return {}

    @app.get("/api/datasets", dependencies=[Depends(refuse_nul_in_query)])
    async def list_datasets(limit: Annotated[int, Query(ge=1, le=100)] = 10) -> dict:
        return {}

    @app.post("/api/bulk")
    async def bulk(items: Annotated[list[int], Body()]) -> dict:
        return {}

    @app.post("/api/limits-by-name")
    async def limits_by_name(body: RootModel[dict[str, Limits]]) -> dict:
        return {}

    @app.get("/collections/{collection_id}/items")
    async def ogc_items(
        collection_id: str, limit: Annotated[int, Query(ge=1, le=10000)] = 10
    ) -> dict:
        return {}

    @app.post("/stac/search")
    async def stac_search(body: Limits) -> dict:
        return {}

    register_error_handlers(app)
    return app


@pytest.fixture
async def api() -> AsyncClient:
    transport = ASGITransport(app=_app())
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _by_type(body: dict) -> dict[str, dict]:
    return {entry["type"]: entry for entry in body["errors"]}


@pytest.mark.anyio
async def test_body_errors_name_fields_and_limits_but_not_values(api: AsyncClient):
    response = await api.post(
        "/api/users",
        json={
            "username": "ab",
            "password": SECRET[:5],
            "role": SECRET,
            "limits": {"max_rows": 0},
            "tags": ["ok", SECRET],
        },
    )
    assert response.status_code == 422
    body = response.json()
    assert SECRET not in response.text.replace(body["detail"], "")
    assert "hunter" not in str(body["errors"])

    entries = {tuple(entry["loc"]): entry for entry in body["errors"]}
    assert entries[("body", "username")] == {
        "loc": ["body", "username"],
        "type": "string_too_short",
        "ctx": {"min_length": 3},
    }
    assert entries[("body", "password")]["ctx"] == {"min_length": 12}
    # The pattern and the submitted value of a pattern error stay out.
    assert entries[("body", "role")] == {
        "loc": ["body", "role"],
        "type": "string_pattern_mismatch",
        "ctx": {},
    }
    assert entries[("body", "limits", "max_rows")]["ctx"] == {"ge": 1}
    assert entries[("body", "tags", 1)]["ctx"] == {"max_length": 4}


@pytest.mark.anyio
async def test_ctx_keeps_only_the_declared_limit(api: AsyncClient):
    """A too-long list reports its limit, not pydantic's count of what was sent."""
    response = await api.post(
        "/api/users",
        json={
            "username": "alice",
            "password": "x" * 12,
            "role": "admin",
            "codes": [1, 2, 3],
        },
    )
    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"loc": ["body", "codes"], "type": "too_long", "ctx": {"max_length": 2}}
    ]


def test_non_finite_limits_are_dropped() -> None:
    """An infinite declared limit would make the JSON response unserializable."""
    from app.standards.ogc.field_errors import field_errors

    entries = field_errors(
        [{"loc": ("body",), "type": "less_than", "ctx": {"lt": float("inf"), "gt": 1}}],
        None,
    )
    assert entries == [{"loc": ["body"], "type": "less_than", "ctx": {"gt": 1}}]


@pytest.mark.anyio
async def test_caller_chosen_keys_never_reach_the_loc(api: AsyncClient):
    response = await api.post(
        "/api/users",
        json={
            "username": "alice",
            "password": "x" * 12,
            "role": "admin",
            f"extra_{SECRET}": 1,
            "labels": {f"key_{SECRET}": "too long"},
        },
    )
    assert response.status_code == 422
    errors = _by_type(response.json())
    assert errors["extra_forbidden"]["loc"] == ["body"]
    assert errors["string_too_long"] == {
        "loc": ["body", "labels"],
        "type": "string_too_long",
        "ctx": {"max_length": 4},
    }
    assert SECRET not in str(response.json()["errors"])


@pytest.mark.anyio
async def test_root_model_key_named_root_is_not_a_field(api: AsyncClient):
    response = await api.post("/api/limits-by-name", json={"root": {"max_rows": 0}})
    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"loc": ["body"], "type": "greater_than_equal", "ctx": {"ge": 1}}
    ]


@pytest.mark.anyio
async def test_query_and_list_body_errors(api: AsyncClient):
    query = await api.get("/api/datasets", params={"limit": 500, SECRET: "1"})
    assert query.status_code == 422
    assert query.json()["errors"] == [
        {"loc": ["query", "limit"], "type": "less_than_equal", "ctx": {"le": 100}}
    ]

    # The NUL guard reports the parameter name the caller sent.
    nul = await api.get("/api/datasets", params={f"{SECRET}\x00": "1"})
    assert nul.json()["errors"] == [
        {"loc": ["query"], "type": "value_error", "ctx": {}}
    ]

    listed = await api.post("/api/bulk", json=[1, SECRET])
    assert listed.json()["errors"] == [
        {"loc": ["body", 1], "type": "int_parsing", "ctx": {}}
    ]


@pytest.mark.anyio
async def test_detail_string_is_unchanged(api: AsyncClient):
    response = await api.get("/api/datasets", params={"limit": 0})
    assert response.json()["detail"] == (
        "query.limit: Input should be greater than or equal to 1"
    )


@pytest.mark.anyio
async def test_entries_are_capped(api: AsyncClient):
    response = await api.post("/api/bulk", json=["x"] * (MAX_FIELD_ERRORS + 25))
    assert response.status_code == 422
    assert len(response.json()["errors"]) == MAX_FIELD_ERRORS


@pytest.mark.anyio
async def test_ogc_error_body_is_unchanged(api: AsyncClient):
    response = await api.get("/collections/roads/items", params={"limit": 0})
    assert response.status_code == 400
    assert response.json() == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "detail": "query.limit: Input should be greater than or equal to 1",
    }


@pytest.mark.anyio
async def test_stac_error_body_is_unchanged(api: AsyncClient):
    response = await api.post("/stac/search", json={"max_rows": 0})
    assert response.status_code == 400
    assert response.json() == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "detail": "body.max_rows: Input should be greater than or equal to 1",
    }


def test_schema_declares_optional_errors() -> None:
    schema = ProblemDetail.model_json_schema()
    assert "errors" not in schema["required"]
    assert "default" not in schema["properties"]["errors"]
    assert "errors" not in ProblemDetail(title="x", status=404, detail="y").model_dump()


@pytest.mark.parametrize(
    ("key", "value", "detail", "error_type"),
    [
        # A tile URL carries its provider key; the nested pydantic error
        # used to quote the whole entry.
        (
            "basemaps",
            [{"url": f"https://tiles.example/{{z}}/{{x}}/{{y}}.png?key={SECRET}"}],
            None,
            "missing",
        ),
        # Userinfo in an endpoint is a credential; its validator's text is fixed.
        (
            "openai_base_url",
            f"https://user:{SECRET}@llm.example/v1",
            "Validation error for 'openai_base_url': "
            "OpenAI-compatible base URL must not contain userinfo",
            "value_error",
        ),
        # Custom validators that quote what they refuse.
        (
            "log_level",
            SECRET,
            "Validation error for 'log_level': invalid value.",
            "value_error",
        ),
        (
            "allowed_email_domains",
            [f"{SECRET}..example"],
            "Validation error for 'allowed_email_domains': invalid value.",
            "value_error",
        ),
        # Numeric settings keep their fixed sentences, range included.
        (
            "login_rate_limit",
            SECRET,
            "Validation error for 'login_rate_limit': "
            "login_rate_limit must be a valid integer",
            "value_error",
        ),
        (
            "login_rate_limit",
            5000,
            "Validation error for 'login_rate_limit': "
            "login_rate_limit must be between 1 and 1000",
            "value_error",
        ),
        # A full-width @ or # makes urlsplit quote the whole netloc.
        (
            "openai_base_url",
            f"https://user:{SECRET}\uff20llm.example/v1",
            "Validation error for 'openai_base_url': "
            "OpenAI-compatible base URL must be an absolute HTTP(S) URL",
            "value_error",
        ),
        (
            "embedding_base_url",
            f"https://user:{SECRET}\uff20llm.example/v1",
            "Validation error for 'embedding_base_url': "
            "OpenAI-compatible base URL must be an absolute HTTP(S) URL",
            "value_error",
        ),
        (
            "public_api_url",
            f"https://{SECRET}\uff03x.example",
            "Validation error for 'public_api_url': "
            "Value must be an absolute http(s) URL",
            "value_error",
        ),
        (
            "public_base_url",
            f"https://user:{SECRET}\uff20x.example",
            "Validation error for 'public_base_url': "
            "Value must be an absolute http(s) URL",
            "value_error",
        ),
        # A custom role's name is a key the caller chose.
        (
            "role_permissions",
            {
                "admin": {"manage_users": True, "manage_settings": True},
                SECRET: {"manage_users": True},
            },
            "Validation error for 'role_permissions': a role in the permission "
            "matrix is malformed or holds a capability only the admin role may hold.",
            "value_error",
        ),
        # No custom validator: pydantic's own message, without the input.
        (
            "ai_send_sample_values",
            SECRET,
            "Validation error for 'ai_send_sample_values': "
            "Input should be a valid boolean, unable to interpret input",
            "bool_parsing",
        ),
    ],
)
@pytest.mark.anyio
async def test_setting_refusal_never_repeats_the_value(
    client: AsyncClient,
    admin_auth_header: dict,
    key: str,
    value: object,
    detail: str | None,
    error_type: str,
):
    """A refused setting names its key in detail and errors, and never the value."""
    response = await client.put(
        "/settings/", json={"settings": {key: value}}, headers=admin_auth_header
    )
    assert response.status_code == 422
    assert SECRET not in response.text
    body = response.json()
    assert body["detail"].startswith(f"Validation error for '{key}': ")
    if detail is not None:
        assert body["detail"] == detail
    assert body["errors"][0] == {
        "loc": ["body", "settings", key],
        "type": error_type,
        "ctx": {},
    }


@pytest.mark.anyio
async def test_unknown_setting_key_is_not_a_field(
    client: AsyncClient, admin_auth_header: dict
):
    """A key outside the registry is refused before it could name a field."""
    response = await client.put(
        "/settings/",
        json={"settings": {f"{SECRET}_key": 1}},
        headers=admin_auth_header,
    )
    assert response.status_code == 400
    assert "errors" not in response.json()


def test_fixed_message_validators_are_registered() -> None:
    from app.modules.settings.router import _FIXED_MESSAGE_VALIDATORS
    from app.modules.settings.schemas import SETTING_VALIDATORS

    assert _FIXED_MESSAGE_VALIDATORS <= set(SETTING_VALIDATORS)


def test_setting_type_refusal_keeps_its_limits() -> None:
    """A value the setting's type refuses reports pydantic's type and limit."""
    from types import SimpleNamespace

    from pydantic import TypeAdapter

    from app.modules.settings.router import _canonicalize_setting_value
    from app.standards.ogc.errors import FieldValidationError

    cfg = SimpleNamespace(_adapter=TypeAdapter(Annotated[int, Field(ge=5)]))
    with pytest.raises(FieldValidationError) as refused:
        _canonicalize_setting_value("example_limit", 2, cfg)
    assert refused.value.field_errors == [
        {
            "loc": ["body", "settings", "example_limit"],
            "type": "greater_than_equal",
            "ctx": {"ge": 5},
        }
    ]
