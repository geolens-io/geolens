"""Only administrator exports are available under /admin/workspace."""

from __future__ import annotations

import uuid

import pytest

from app.core.permissions import DEFAULT_ROLE_PERMISSIONS, TRANSFER_WORKSPACE

_EXPORTS = "/admin/workspace/exports"
_STATUS = _EXPORTS + "/{export_id}"
_FILE = _STATUS + "/files/{position}"


def test_only_the_four_export_operations_are_mounted_and_documented():
    from app.api.main import app
    from app.api.openapi_contract import _iter_api_routes

    expected = sorted(
        [(_EXPORTS, "post"), (_STATUS, "get"), (_STATUS, "delete"), (_FILE, "get")]
    )
    assert (
        sorted(
            (ctx.path, method.lower())
            for ctx in _iter_api_routes(app)
            if ctx.path.startswith("/admin/workspace")
            for method in ctx.route.methods
        )
        == expected
    )
    paths = app.openapi()["paths"]
    assert (
        sorted(
            (path, method)
            for path, operations in paths.items()
            if path.startswith("/admin/workspace")
            for method in operations
        )
        == expected
    )
    for path, method in expected:
        assert paths[path][method]["security"] == [
            {"OAuth2PasswordBearer": []},
            {"ApiKeyHeader": []},
        ]


def test_export_contract_distinguishes_estimates_and_jobs():
    from app.api.main import app

    schema = app.openapi()
    paths = schema["paths"]
    start = paths[_EXPORTS]["post"]
    body = start["requestBody"]
    assert not body.get("required")
    request = body["content"]["application/json"]["schema"]
    assert request["additionalProperties"] is False
    fields = request["properties"]
    assert fields["dry_run"]["default"] is False
    assert fields["include_originals"]["default"] is True
    selection = next(s for s in fields["selection"]["anyOf"] if s["type"] == "array")
    assert selection["items"]["format"] == "uuid"
    assert (selection["minItems"], selection["maxItems"]) == (1, 10_000)

    def response_fields(operation, code):
        content = operation["responses"][code]["content"]
        ref = content["application/json"]["schema"]["$ref"]
        return set(schema["components"]["schemas"][ref.split("/")[-1]]["required"])

    assert response_fields(start, "200") == {"estimate"}
    assert response_fields(start, "202") == {"id", "job_id", "status", "estimate"}
    assert {
        "manifest_position",
        "package_id",
        "files",
        "job",
        "report",
    } <= response_fields(paths[_STATUS]["get"], "200")
    assert response_fields(paths[_STATUS]["delete"], "200") == {"id", "status"}


def test_export_contract_describes_problem_details_and_policy_retries():
    from app.api.main import app

    paths = app.openapi()["paths"]
    start = paths[_EXPORTS]["post"]["responses"]
    status = paths[_STATUS]["get"]["responses"]
    delete = paths[_STATUS]["delete"]["responses"]
    download = paths[_FILE]["get"]["responses"]
    for responses, extra in (
        (start, {"409", "413"}),
        (status, set()),
        (delete, {"409", "502"}),
        (download, {"409", "410", "412", "416", "502"}),
    ):
        for code in {"401", "403", "404", "422", "503"} | extra:
            assert responses[code]["content"] == {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetail"}
                }
            }
    for responses in (start, download):
        retry = responses["403"]["headers"]["Retry-After"]
        assert not retry.get("required")
        assert retry["schema"] == {"type": "integer", "minimum": 0}
    for responses in (status, delete):
        assert "Retry-After" not in responses["403"].get("headers", {})
    assert "detail.export_id" in start["409"]["description"]
    assert "detail.ids" in start["422"]["description"]
    assert "queue" in start["503"]["description"]
    assert "database" in start["503"]["description"]


def test_download_contract_describes_ranges_and_conditional_requests():
    from app.api.main import app

    download = app.openapi()["paths"][_FILE]["get"]
    assert {p["name"] for p in download["parameters"] if p["in"] == "header"} >= {
        "Range",
        "If-Range",
        "If-Match",
        "If-None-Match",
    }
    responses = download["responses"]
    assert "content" not in responses["304"]
    for code in ("200", "206", "304", "412", "416"):
        headers = responses[code]["headers"]
        assert headers["ETag"]["schema"]["type"] == "string"
        assert ("Accept-Ranges" in headers) == (code != "412")
        assert ("Content-Range" in headers) == (code in {"206", "416"})
    for code in ("200", "206"):
        assert responses[code]["content"] == {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        }


@pytest.mark.anyio
async def test_even_an_administrator_cannot_open_an_import(client, admin_auth_header):
    response = await client.post(
        "/admin/workspace/imports", json={}, headers=admin_auth_header
    )
    assert response.status_code == 404


@pytest.mark.anyio
async def test_export_checks_permission_before_reading_the_body(
    client, editor_auth_header, admin_auth_header, monkeypatch
):
    reads = []

    async def body():
        reads.append(True)
        yield b'{"dry_run":true}'

    async def assert_refused(headers):
        status = f"{_EXPORTS}/{uuid.uuid4()}"
        responses = [
            await client.post(_EXPORTS, headers=headers, content=body()),
            await client.get(status, headers=headers),
            await client.get(f"{status}/files/0", headers=headers),
            await client.delete(status, headers=headers),
        ]
        assert [response.status_code for response in responses] == [403] * 4

    assert (await client.post(_EXPORTS, content=body())).status_code == 401
    await assert_refused(editor_auth_header)
    monkeypatch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, False)
    await assert_refused(admin_auth_header)
    assert not reads
