"""Regression coverage for the generated API contract."""

from __future__ import annotations

import ast
import inspect
import re
import textwrap

from app.api.main import app
from app.api.openapi_contract import _iter_api_routes


def _openapi() -> dict:
    app.openapi_schema = None
    return app.openapi()


def _literal_http_statuses(node: ast.AST) -> set[int]:
    """Resolve literal FastAPI status expressions used by route handlers."""
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return {node.value}
    if isinstance(node, ast.Attribute):
        match = re.match(r"HTTP_(\d{3})_", node.attr)
        return {int(match.group(1))} if match else set()
    if isinstance(node, ast.IfExp):
        return _literal_http_statuses(node.body) | _literal_http_statuses(node.orelse)
    return set()


def _direct_http_exception_statuses(endpoint) -> set[int]:
    source = textwrap.dedent(inspect.getsource(endpoint))
    tree = ast.parse(source)
    statuses: set[int] = set()
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        function_name = (
            call.func.id
            if isinstance(call.func, ast.Name)
            else call.func.attr
            if isinstance(call.func, ast.Attribute)
            else None
        )
        if function_name != "HTTPException":
            continue
        status_node = next(
            (
                keyword.value
                for keyword in call.keywords
                if keyword.arg == "status_code"
            ),
            call.args[0] if call.args else None,
        )
        if status_node is not None:
            statuses.update(_literal_http_statuses(status_node))
    return statuses


def test_problem_details_use_runtime_media_type_and_schema() -> None:
    spec = _openapi()
    response = spec["paths"]["/maps/"]["get"]["responses"]["400"]

    assert response["content"] == {
        "application/problem+json": {
            "schema": {"$ref": "#/components/schemas/ProblemDetail"}
        }
    }


def test_problem_detail_accepts_structured_runtime_details() -> None:
    spec = _openapi()
    detail_schema = spec["components"]["schemas"]["ProblemDetail"]["properties"][
        "detail"
    ]

    assert {item.get("type") for item in detail_schema["anyOf"]} == {
        "string",
        "object",
        "array",
    }


def test_openapi_documents_all_runtime_authentication_forms() -> None:
    spec = _openapi()

    schemes = spec["components"]["securitySchemes"]
    assert schemes["ApiKeyHeader"] == {
        "type": "apiKey",
        "in": "header",
        "name": "X-Api-Key",
        "description": "GeoLens API key. Preferred API-key transport.",
    }
    assert schemes["ApiKeyQuery"]["name"] == "api_key"

    protected = spec["paths"]["/admin/users/"]["get"]["security"]
    assert {} not in protected
    assert protected == [
        {"OAuth2PasswordBearer": []},
        {"ApiKeyHeader": []},
        {"ApiKeyQuery": []},
    ]


def test_openapi_marks_optional_identity_as_anonymous_capable() -> None:
    spec = _openapi()
    expected = [
        {},
        {"OAuth2PasswordBearer": []},
        {"ApiKeyHeader": []},
        {"ApiKeyQuery": []},
    ]

    assert spec["paths"]["/search/datasets/"]["get"]["security"] == expected

    # Public STAC operations resolve credentials at runtime but intentionally
    # use the schema-free optional dependency so generated clients stay public.
    stac_collection = spec["paths"]["/stac/collections/{collection_id}"]["get"]
    assert "security" not in stac_collection


def test_rate_limited_operations_document_problem_429() -> None:
    spec = _openapi()
    response = spec["paths"]["/auth/login"]["post"]["responses"]["429"]

    assert response["content"]["application/problem+json"]["schema"] == {
        "$ref": "#/components/schemas/ProblemDetail"
    }
    assert response["headers"]["Retry-After"]["schema"]["type"] == "integer"
    # The shared limiter has a global default, so undecorated routes also expose
    # 429. Exempt tile routes document their own render-capacity 429.
    assert "429" in spec["paths"]["/auth/config/"]["get"]["responses"]
    vector = spec["paths"]["/tiles/{table_path}/{z}/{x}/{y}.pbf"]["get"]
    clusters = spec["paths"]["/tiles/clusters/{table_path}/{z}/{x}/{y}.pbf"]["get"]
    assert "429" in vector["responses"]
    assert "429" in clusters["responses"]
    raster_proxy = spec["paths"]["/tiles/raster-proxy/{dataset_id}/{z}/{x}/{y}.{fmt}"][
        "get"
    ]
    assert "429" in raster_proxy["responses"]


def test_global_exception_contracts_cover_reachable_operations() -> None:
    spec = _openapi()

    db_backed = spec["paths"]["/admin/users/"]["get"]["responses"]
    assert db_backed["503"]["content"]["application/problem+json"]["schema"] == {
        "$ref": "#/components/schemas/ProblemDetail"
    }

    health = spec["paths"]["/health"]["get"]["responses"]
    assert "500" in health
    assert health["503"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HealthResponse"
    }


def test_non_streaming_ai_operations_document_upstream_failures() -> None:
    spec = _openapi()

    for path in (
        "/ai/generate-map/",
        "/ai/chat/",
        "/ai/metadata/summary/",
        "/ai/metadata/keywords/",
        "/ai/metadata/lineage/",
        "/ai/metadata/quality-statement/",
    ):
        response = spec["paths"][path]["post"]["responses"]["502"]
        assert response["content"]["application/problem+json"]["schema"] == {
            "$ref": "#/components/schemas/ProblemDetail"
        }


def test_upload_quota_and_upstream_failures_are_route_scoped() -> None:
    spec = _openapi()

    quota_routes = (
        "/ingest/upload",
        "/ingest/upload/presigned",
        "/ingest/upload/presigned/{job_id}/complete",
        "/datasets/{dataset_id}/reupload",
        "/datasets/{dataset_id}/reupload/presigned",
        "/datasets/{dataset_id}/reupload/presigned/{job_id}/complete",
    )
    for path in quota_routes:
        assert "413" in spec["paths"][path]["post"]["responses"]

    upstream_routes = (
        "/ingest/upload/presigned",
        "/ingest/upload/presigned/{job_id}/complete",
        "/datasets/{dataset_id}/reupload/service/preview",
        "/datasets/{dataset_id}/reupload/presigned",
        "/datasets/{dataset_id}/reupload/presigned/{job_id}/complete",
        "/services/stac/collections",
        "/services/stac/search",
    )
    for path in upstream_routes:
        assert "502" in spec["paths"][path]["post"]["responses"]

    for path, method in (
        ("/ingest/upload/config", "get"),
        ("/ingest/upload", "post"),
        ("/services/stac/connect", "post"),
        ("/services/stac/import", "post"),
    ):
        assert "502" not in spec["paths"][path][method]["responses"]


def test_embedding_changing_settings_routes_document_409_and_503() -> None:
    spec = _openapi()

    for path in ("/settings/", "/settings/reset/", "/config-ops/import/"):
        method = "put" if path == "/settings/" else "post"
        responses = spec["paths"][path][method]["responses"]
        assert "409" in responses
        assert "503" in responses


def test_frontend_settings_dependencies_are_in_openapi() -> None:
    spec = _openapi()

    edition = spec["paths"]["/settings/edition/"]["get"]
    assert "security" not in edition
    assert set(edition["responses"]) == {"200", "429", "500"}

    for path in (
        "/settings/feature-flags/",
        "/settings/branding/",
        "/settings/basemaps/",
        "/settings/map-defaults/",
        "/settings/enabled-plugins/",
        "/settings/tile-config/",
    ):
        operation = spec["paths"][path]["get"]
        assert "security" not in operation
        assert set(operation["responses"]) == {"200", "429", "500", "503"}

    enterprise_tabs = spec["paths"]["/settings/enterprise-tabs/"]["get"]
    assert {} not in enterprise_tabs["security"]
    assert {next(iter(item)) for item in enterprise_tabs["security"]} == {
        "OAuth2PasswordBearer",
        "ApiKeyHeader",
        "ApiKeyQuery",
    }


def test_stac_item_operations_publish_typed_geojson_responses() -> None:
    spec = _openapi()
    expected = {
        ("/stac/collections/{collection_id}/items", "get"): (
            "StacItemCollectionResponse"
        ),
        ("/stac/collections/{collection_id}/items/{item_id}", "get"): (
            "StacItemResponse"
        ),
        ("/stac/items/{item_id}", "get"): "StacItemResponse",
        ("/stac/search", "get"): "StacItemCollectionResponse",
        ("/stac/search", "post"): "StacItemCollectionResponse",
    }

    for (path, method), schema_name in expected.items():
        content = spec["paths"][path][method]["responses"]["200"]["content"]
        assert content == {
            "application/geo+json": {
                "schema": {"$ref": f"#/components/schemas/{schema_name}"}
            }
        }

    collections = spec["components"]["schemas"]["StacCollectionListResponse"]
    assert collections["properties"]["collections"]["items"] == {
        "$ref": "#/components/schemas/StacCollection"
    }

    bbox_options = spec["components"]["schemas"]["StacItemResponse"]["properties"][
        "bbox"
    ]["anyOf"]
    assert {
        (option.get("minItems"), option.get("maxItems"))
        for option in bbox_options
        if option.get("type") == "array"
    } == {(4, 4), (6, 6)}


def test_sse_contract_describes_frames_and_decoded_event_payloads() -> None:
    spec = _openapi()

    expected_models = {
        "/ai/generate-map/stream/": {
            "SSEToolStartEvent",
            "SSEToolResultEvent",
            "SSEMapDoneEvent",
            "SSEErrorEvent",
        },
        "/ai/chat/stream/": {
            "SSETokenEvent",
            "SSEToolStartEvent",
            "SSEToolResultEvent",
            "SSEActionsEvent",
            "SSEChatDoneEvent",
            "SSEErrorEvent",
        },
    }

    for path, model_names in expected_models.items():
        content = spec["paths"][path]["post"]["responses"]["200"]["content"]
        assert set(content) == {"text/event-stream"}
        media = content["text/event-stream"]
        assert media["schema"]["type"] == "string"
        assert media["example"].startswith("event:")
        assert "discriminator" not in media["x-geolens-event-schema"]
        assert {
            ref["$ref"].rsplit("/", 1)[-1]
            for ref in media["x-geolens-event-schema"]["oneOf"]
        } == model_names
        assert model_names <= set(spec["components"]["schemas"])


def test_critical_contract_schemas_include_examples() -> None:
    spec = _openapi()
    schemas = spec["components"]["schemas"]

    for schema_name in (
        "ProblemDetail",
        "StatusUpdate",
        "StatusUpdateResponse",
        "DatasetMeta",
        "StacItemResponse",
        "StacItemCollectionResponse",
        "StacSearchBody",
    ):
        assert schemas[schema_name]["examples"], schema_name

    # Keep the established generated-SDK component name while new backend call
    # sites use the compatibility alias ``DatasetMetaUpdate``.
    assert "DatasetMetaUpdate" not in schemas


def test_internal_pagination_prefers_skip_with_deprecated_offset_alias() -> None:
    spec = _openapi()

    for path in (
        "/audit/datasets/{dataset_id}/column-ddl",
        "/datasets/{dataset_id}/vrt/generations/",
    ):
        parameters = {
            item["name"]: item for item in spec["paths"][path]["get"]["parameters"]
        }
        assert parameters["skip"]["schema"]["minimum"] == 0
        assert parameters["offset"]["deprecated"] is True
        assert parameters["offset"]["schema"]["anyOf"][0]["minimum"] == 0


def test_direct_route_http_exceptions_are_documented() -> None:
    """Prevent direct handler raises from drifting beyond OpenAPI responses.

    This must not walk ``app.routes``
    directly: fastapi 0.140 does not flatten included routers there, so a
    direct walk sees 1 of 265 operations (``/health``, which raises nothing)
    and stays green regardless of what the other 264 handlers raise.
    ``_iter_api_routes`` reads the flattened table instead, and the floor
    assertion below turns any future lazy-scan regression into a loud
    failure rather than a silent no-op (same shape as
    test_rule1_structural.py::test_route_walk_sees_the_full_route_table).
    """
    spec = _openapi()
    missing: list[str] = []
    contexts = _iter_api_routes(app)

    for ctx in contexts:
        route = ctx.route
        if not route.include_in_schema:
            continue
        raised = _direct_http_exception_statuses(route.endpoint)
        if not raised:
            continue
        for method in route.methods or ():
            operation = spec["paths"][ctx.path_format].get(method.lower())
            if operation is None:
                continue
            documented = {
                int(code) for code in operation["responses"] if code.isdigit()
            }
            for status_code in sorted(raised - documented):
                missing.append(f"{method} {ctx.path_format}: {status_code}")

    assert len(contexts) > 200, (
        f"route walk saw only {len(contexts)} APIRoute contexts — expected "
        "the flattened table (>200). fastapi's lazy include_router behavior "
        "has likely changed; fix the walk before trusting this test."
    )
    assert missing == []


def test_openapi_has_no_dangling_local_ref_pointers() -> None:
    """Every $ref in the exported document must resolve within the document.

    Raw ``responses=`` schemas built with ``model_json_schema()`` carry
    ``#/$defs/...`` pointers that dangle at document scope and make strict
    consumers (docs generators, ref bundlers) reject the whole contract —
    use ``inline_json_schema()`` for those instead.
    """
    spec = _openapi()
    dangling: list[str] = []

    def resolve(pointer: str) -> bool:
        node: object = spec
        for token in pointer.lstrip("#/").split("/"):
            token = token.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or token not in node:
                return False
            node = node[token]
        return True

    def walk(node: object, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref" and isinstance(value, str) and value.startswith("#"):
                    if not resolve(value):
                        dangling.append(f"{path}: {value}")
                else:
                    walk(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}/{index}")

    walk(spec, "")
    assert dangling == []


def test_read_gated_gets_do_not_publish_the_write_403_description() -> None:
    """F19: a GET gated by visibility/read access must not claim its 403 is
    about lacking write access — that description belongs to mutation
    endpoints on the same router (``ERROR_RESPONSES_WRITE`` is the router
    default and is only correct for those).
    """
    spec = _openapi()
    write_403 = "Forbidden — caller lacks write access"

    for path, method in (
        ("/datasets/", "get"),
        ("/maps/{map_id}", "get"),
        ("/datasets/{dataset_id}/versions/", "get"),
        ("/records/{record_id}/contacts/", "get"),
        ("/catalog/collections/{collection_id}", "get"),
        ("/datasets/{dataset_id}/vrt-sources/", "get"),
    ):
        description = spec["paths"][path][method]["responses"]["403"]["description"]
        assert description != write_403, (
            f"{method.upper()} {path} still publishes the write-flavored 403"
        )

    # A GET genuinely gated by write/ownership access keeps the accurate
    # write-flavored description — the override is per-route, not blanket.
    history = spec["paths"]["/maps/{map_id}/history"]["get"]
    assert history["responses"]["403"]["description"] == write_403


def test_config_ops_and_source_health_tags_are_title_case() -> None:
    """F31: every OpenAPI tag in the published spec matches Title Case."""
    spec = _openapi()

    assert "config-ops" not in spec["paths"]["/config-ops/export/"]["get"]["tags"]
    assert "Config Ops" in spec["paths"]["/config-ops/export/"]["get"]["tags"]

    health_op = spec["paths"]["/datasets/{dataset_id}/source-health/"]["post"]
    assert "Datasets - Source health" not in health_op["tags"]
    assert "Datasets - Source Health" in health_op["tags"]


def _published_post_endpoint(path: str):
    """The handler behind the schema-visible POST operation at *path*.

    Two traps here. The auth routes register twice (dual-shape), so
    ``include_in_schema`` picks the half that reaches the spec. And routes
    included from a router stay NESTED under fastapi 0.140 — a plain scan of
    ``app.routes`` sees almost none of the API — so this walks the flattened
    route contexts, whose ``path_format`` carries the effective full path.
    """
    for ctx in _iter_api_routes(app):
        if (
            ctx.path_format == path
            and "POST" in (ctx.route.methods or ())
            and ctx.route.include_in_schema
        ):
            return ctx.route.endpoint
    raise AssertionError(f"no published POST route at {path}")


def _called_helper_names(endpoint, candidates: set[str]) -> set[str]:
    """Which of *candidates* the handler calls directly."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(endpoint)))
    return {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in candidates
    }


def test_cookie_session_operations_declare_their_negotiation_headers() -> None:
    """The cookie-mode headers are published parameters, not prose.

    The three session-lifecycle operations must declare the inputs that
    establish, refresh, or revoke a browser cookie session; otherwise a
    generated SDK or the docs request form cannot express them.

    The expectation is derived from each handler's own body — which cookies.py
    helper it calls decides which header is an input — so the declaration
    cannot drift away from the enforcement in either direction: start
    enforcing CSRF somewhere new without declaring it, or declare a header no
    handler reads, and this fails.
    """
    from app.modules.auth.cookies import AUTH_MODE_HEADER, CSRF_HEADER_NAME

    spec = _openapi()
    helper_header = {
        "wants_cookie_auth": AUTH_MODE_HEADER,
        "enforce_csrf": CSRF_HEADER_NAME,
    }
    # Pinned as well as derived: logout deliberately never negotiates (it
    # accepts the cookie and clears it unconditionally), and a change to that
    # should have to edit this table rather than pass silently.
    expected_helpers = {
        "/auth/login": {"wants_cookie_auth"},
        "/auth/refresh/": {"wants_cookie_auth", "enforce_csrf"},
        "/auth/logout/": {"enforce_csrf"},
        "/auth/oauth/exchange/": {"wants_cookie_auth"},
    }

    for path, helpers in expected_helpers.items():
        endpoint = _published_post_endpoint(path)
        assert _called_helper_names(endpoint, set(helper_header)) == helpers, (
            f"{path} no longer calls the helpers this test was written against"
        )

        # .get: an operation with no parameters at all omits the key entirely,
        # which is the exact state this test exists to catch — read it as an
        # empty set so the failure is the set comparison, not a KeyError.
        published = {
            param["name"]: param
            for param in spec["paths"][path]["post"].get("parameters", [])
        }
        assert set(published) == {helper_header[helper] for helper in helpers}, path

        for name, param in published.items():
            assert param["in"] == "header", (path, name)
            # Optional, nullable, and defaultless is the compatibility
            # contract: a caller that sends neither header gets the
            # pre-GH-1302 token-in-body response byte for byte.
            assert param["required"] is False, (path, name)
            assert param["schema"]["anyOf"] == [{"type": "string"}, {"type": "null"}], (
                path,
                name,
            )
            assert "default" not in param["schema"], (path, name)
            assert param["description"], (path, name)


def test_inline_json_schema_rejects_recursive_model() -> None:
    """A self-referential model must fail fast, not loop forever."""
    import pytest
    from pydantic import BaseModel

    from app.modules.catalog.features.schemas import inline_json_schema

    class Node(BaseModel):
        children: list["Node"] = []

    with pytest.raises(ValueError, match="recursive"):
        inline_json_schema(Node)


# ---------------------------------------------------------------------------
# The contract must describe what the app returns and accepts, not
# FastAPI's defaults where the app overrides them at runtime.
# ---------------------------------------------------------------------------

_SEARCH_OPERATIONS = ("/search/datasets/", "/collections/datasets/items")


def test_validation_errors_publish_the_runtime_problem_detail_body() -> None:
    """Every 422 is served as RFC 7807, so none may declare HTTPValidationError.

    The app-wide ``RequestValidationError`` handler answers
    ``application/problem+json`` with a ``ProblemDetail`` whose ``detail`` is a
    flattened string. FastAPI's stock ``HTTPValidationError`` describes neither
    that media type nor that shape, and generated clients inherit both.
    """
    schema = _openapi()
    offenders = []
    for path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if not isinstance(operation, dict):
                continue
            response = operation.get("responses", {}).get("422")
            if response is None:
                continue
            content = response.get("content", {})
            if list(content) != ["application/problem+json"]:
                offenders.append((method, path, list(content)))
            elif content["application/problem+json"]["schema"] != {
                "$ref": "#/components/schemas/ProblemDetail"
            }:
                offenders.append((method, path, "wrong schema"))
    assert not offenders, f"422 responses not matching the runtime body: {offenders}"

    schemas = schema["components"]["schemas"]
    for orphan in ("HTTPValidationError", "ValidationError"):
        assert orphan not in schemas, (
            f"{orphan} is still published but no response can return it."
        )


def test_search_operations_declare_keywords_as_a_query_parameter() -> None:
    """`keywords` is a query parameter on both search GETs, never a request body.

    A `list[str]` field on a `Depends()`-bound Pydantic model is read by FastAPI
    as an `application/json` body — on a GET. A generated client sends it as a
    body and silently receives unfiltered results.
    """
    schema = _openapi()
    for path in _SEARCH_OPERATIONS:
        operation = schema["paths"][path]["get"]
        assert "requestBody" not in operation, (
            f"{path} declares a request body on a GET: {operation.get('requestBody')}"
        )
        parameters = {p["name"]: p for p in operation["parameters"]}
        assert "keywords" in parameters, f"{path} does not declare keywords"
        assert parameters["keywords"]["in"] == "query"
        assert parameters["keywords"]["schema"]["anyOf"][0] == {
            "items": {"type": "string"},
            "type": "array",
        }


def test_search_operations_declare_filter_lang_under_its_wire_name() -> None:
    """`filter-lang` is published under the name the handler actually reads.

    Pydantic's synthesized `__init__` cannot name a parameter `filter-lang`, so
    a `Depends()`-bound model falls back to the field name and advertises
    `cql2_filter_lang`. A client generated from that sends a parameter the
    handler never reads, and the filter language is silently ignored.
    """
    schema = _openapi()
    for path in _SEARCH_OPERATIONS:
        parameters = {p["name"] for p in schema["paths"][path]["get"]["parameters"]}
        assert "filter-lang" in parameters, f"{path} does not declare filter-lang"
        assert "cql2_filter_lang" not in parameters, (
            f"{path} publishes the field name instead of the wire name."
        )
        assert "params" not in parameters, (
            f"{path} collapsed its query model into a single scalar — see "
            "_repair_depends_bound_query_model."
        )


def test_both_catalog_filters_state_their_limits() -> None:
    schema = _openapi()
    for path in _SEARCH_OPERATIONS:
        parameters = {
            p["name"]: p.get("description") or ""
            for p in schema["paths"][path]["get"]["parameters"]
        }
        for limit in ("50 levels", "20 times", "CQL2 JSON takes none"):
            assert limit in parameters["filter"], path


def test_retained_validation_model_keeps_the_schema_it_references() -> None:
    """Never delete a schema a retained one still points at.

    `HTTPValidationError` holds the only `$ref` to `ValidationError`. If an
    operation keeps the container alive, the leaf has to stay too — dropping it
    publishes a dangling `$ref`, which breaks SDK generation rather than tidying
    anything. Not reachable from the live app today, because no operation names
    `HTTPValidationError` explicitly; that is exactly why it needs a direct test.
    """
    from app.api.openapi_contract import _drop_unreferenced_validation_models

    referenced = {
        "paths": {
            "/x": {
                "get": {
                    "responses": {
                        "422": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/"
                                        "HTTPValidationError"
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "components": {
            "schemas": {
                "HTTPValidationError": {
                    "properties": {
                        "detail": {
                            "items": {"$ref": "#/components/schemas/ValidationError"}
                        }
                    }
                },
                "ValidationError": {"type": "object"},
            }
        },
    }
    _drop_unreferenced_validation_models(referenced)
    assert set(referenced["components"]["schemas"]) == {
        "HTTPValidationError",
        "ValidationError",
    }, "the leaf was dropped while its container survived — dangling $ref"

    # The other direction still has to work, or the pass does nothing.
    unreferenced = {
        "paths": {"/x": {"get": {"responses": {"200": {}}}}},
        "components": {
            "schemas": {
                "HTTPValidationError": {
                    "properties": {
                        "detail": {
                            "items": {"$ref": "#/components/schemas/ValidationError"}
                        }
                    }
                },
                "ValidationError": {"type": "object"},
                "Kept": {"type": "object"},
            }
        },
    }
    _drop_unreferenced_validation_models(unreferenced)
    assert set(unreferenced["components"]["schemas"]) == {"Kept"}


async def test_snapshot_and_served_openapi_share_the_api_server() -> None:
    """app.openapi() and the served /openapi.json both list /api once."""
    from httpx import ASGITransport, AsyncClient

    assert _openapi()["servers"] == [{"url": "/api"}]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["servers"] == [{"url": "/api"}]


def test_story_summary_stays_a_published_schema_with_chapter_count():
    """SDK consumers import StorySummary by name; the list item keeps it."""
    schemas = _openapi()["components"]["schemas"]
    assert "chapter_count" in schemas["StorySummary"]["properties"]
    assert "chapter_count" not in schemas["StoryResponse"]["properties"]
