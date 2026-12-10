"""Tests for SQL schema context builder and SQL generation prompt."""

import re

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.processing.ai.chat_service import (
    _handle_query_data,
    _execute_chat_tool,
    build_chat_system_prompt,
)
from app.processing.ai.constants import tool_label
from app.processing.ai.schemas import ChatMapLayer
from app.processing.ai.tools import CHAT_TOOLS_ANTHROPIC
from app.processing.ai.sql_generator import (
    SQL_SYSTEM_PROMPT,
    build_sql_schema_context,
    build_sql_user_message,
)
from app.platform.sandbox.validator import validate_sql
from app.platform.extensions.defaults import DefaultProcessingPort
from app.platform.sandbox.schemas import SandboxError, SandboxResult
from tests.ai_tool_doubles import judge_with_the_given_roles


@pytest.fixture(autouse=True)
def _tools_judge_with_the_given_roles(monkeypatch):
    """These tools run on fake sessions, which can't re-read the caller."""
    judge_with_the_given_roles(monkeypatch, {"admin"})


_default_port = DefaultProcessingPort()


def _proximity_forms() -> list[tuple[str, str]]:
    """(lead paragraph, one-line template) pairs from the prompt's Proximity section."""
    section = SQL_SYSTEM_PROMPT.split("## Proximity\n", 1)[1].split("\n## ", 1)[0]
    paragraphs = [p for p in section.split("\n\n") if p.strip()]
    return [
        (lead, " ".join(line.strip() for line in block.splitlines()))
        for lead, block in zip(paragraphs, paragraphs[1:])
        if block.startswith("  ")
    ]


def _proximity_form(lead_start: str) -> str:
    return next(t for lead, t in _proximity_forms() if lead.startswith(lead_start))


def _make_layer(
    *,
    table_name: str = "cities",
    geometry_type: str | None = "POINT",
    column_info: list[dict] | None = None,
) -> ChatMapLayer:
    """Helper to create a ChatMapLayer for testing."""
    return ChatMapLayer(
        id="layer-1",
        name="Cities",
        dataset_id="ds-1",
        dataset_table_name=table_name,
        geometry_type=geometry_type,
        column_info=column_info,
    )


class TestSchemaContext:
    """Tests for build_sql_schema_context()."""

    def test_single_layer_produces_ddl_with_data_prefix(self):
        layer = _make_layer(
            column_info=[
                {"name": "ogc_fid", "type": "integer"},
                {"name": "name", "type": "text"},
            ],
        )
        result = build_sql_schema_context([layer])
        assert "CREATE TABLE data.cities" in result

    def test_column_info_items_appear_in_ddl(self):
        layer = _make_layer(
            column_info=[
                {"name": "ogc_fid", "type": "integer"},
                {"name": "name", "type": "text"},
                {"name": "population", "type": "bigint"},
            ],
        )
        result = build_sql_schema_context([layer])
        assert "ogc_fid integer" in result
        assert "name text" in result
        assert "population bigint" in result

    def test_geometry_type_appears_as_comment(self):
        layer = _make_layer(geometry_type="POINT")
        result = build_sql_schema_context([layer])
        assert "Geometry: POINT" in result
        assert "geom_4326" in result

    def test_truncation_at_50_columns(self):
        cols = [{"name": f"col_{i}", "type": "text"} for i in range(60)]
        layer = _make_layer(column_info=cols)
        result = build_sql_schema_context([layer])
        # First 50 should be present
        assert "col_0 text" in result
        assert "col_49 text" in result
        # Column 50+ should NOT be present individually
        assert "col_50 text" not in result
        # Truncation message should appear
        assert "-- ... and 10 more columns" in result

    def test_no_geometry_omits_geom_column(self):
        layer = _make_layer(
            geometry_type=None,
            column_info=[{"name": "id", "type": "integer"}],
        )
        result = build_sql_schema_context([layer])
        assert "geom_4326" not in result
        assert "-- No geometry column" in result

    def test_multiple_layers_produce_multiple_ddl_blocks(self):
        layer1 = _make_layer(
            table_name="cities",
            column_info=[{"name": "name", "type": "text"}],
        )
        layer2 = ChatMapLayer(
            id="layer-2",
            name="Countries",
            dataset_id="ds-2",
            dataset_table_name="countries",
            geometry_type="MULTIPOLYGON",
            column_info=[{"name": "name", "type": "text"}],
        )
        result = build_sql_schema_context([layer1, layer2])
        assert "CREATE TABLE data.cities" in result
        assert "CREATE TABLE data.countries" in result
        # Separated by blank lines
        assert "\n\n" in result

    def test_empty_column_info_none(self):
        layer = _make_layer(column_info=None)
        result = build_sql_schema_context([layer])
        assert "CREATE TABLE data.cities" in result

    def test_empty_column_info_empty_list(self):
        layer = _make_layer(column_info=[])
        result = build_sql_schema_context([layer])
        assert "CREATE TABLE data.cities" in result


class TestSqlPrompt:
    """Tests for SQL_SYSTEM_PROMPT + build_sql_user_message().

    The prompt is split — static reference in the (cacheable)
    system prompt, schema + question in the user message. The combined text
    keeps the pre-split assertions meaningful.
    """

    def setup_method(self):
        self.schema = "CREATE TABLE data.cities (\n  name text\n);"
        self.user_message = build_sql_user_message(
            question="How many cities per country?",
            schema_context=self.schema,
        )
        self.prompt = SQL_SYSTEM_PROMPT + "\n" + self.user_message

    def test_system_prompt_is_static(self):
        """The cacheable prefix must not contain per-call content."""
        assert "How many cities per country?" not in SQL_SYSTEM_PROMPT
        assert self.schema not in SQL_SYSTEM_PROMPT

    def test_user_message_carries_schema_and_question(self):
        assert self.schema in self.user_message
        assert "How many cities per country?" in self.user_message

    def test_includes_all_8_postgis_functions(self):
        required = [
            "ST_Intersects",
            "ST_Contains",
            "ST_Within",
            "ST_Buffer",
            "ST_Area",
            "ST_Distance",
            "ST_Union",
            "ST_Centroid",
        ]
        for fn in required:
            assert fn in self.prompt, f"Missing PostGIS function: {fn}"

    def test_includes_geography_cast(self):
        assert "::geography" in self.prompt

    def test_does_not_claim_geography_st_dwithin_uses_the_spatial_index(self):
        for claim in ("uses spatial index", "uses the spatial index"):
            for line in SQL_SYSTEM_PROMPT.splitlines():
                assert not (claim in line and "ST_DWithin" in line), line
        assert "ST_DWithin on geography" in SQL_SYSTEM_PROMPT
        assert "CANNOT use the spatial index" in SQL_SYSTEM_PROMPT

    def test_example_prefilters_take_their_radius_from_the_outer_side(self):
        examples = SQL_SYSTEM_PROMPT.split("## Example Queries", 1)[1].split(
            "## Constraints", 1
        )[0]
        lines = examples.splitlines()
        planar = [i for i, ln in enumerate(lines) if "cos(radians(" in ln]
        assert planar
        for i in planar:
            sides = re.search(
                r"ST_DWithin\((\w+)\.geom_4326, (\w+)\.geom_4326", lines[i]
            )
            assert sides, lines[i]
            assert set(re.findall(r"ST_Y(?:Min|Max)\((\w+)\.", lines[i])) == {sides[1]}
            assert "ST_DWithin(" in lines[i + 1] and "::geography" in lines[i + 1]

    def test_the_planar_prefilter_form_passes_the_sandbox_validator(self):
        clause = _proximity_form("When BOTH sides are points").replace("<METERS>", "50")
        validate_sql(f"SELECT count(*) FROM data.a a JOIN data.b b ON {clause}")

    @pytest.mark.anyio
    # At 89.9 the pair reaches further north than `a`, where a degree of
    # longitude is shorter; the radius covers it only through the
    # latitude-plus-radius term.
    @pytest.mark.parametrize("lat", [0, 60, 89.5, 89.9])
    @pytest.mark.parametrize("azimuth", [0, 45, 90])
    async def test_planar_prefilter_keeps_a_pair_the_geography_test_keeps(
        self, test_db_session, lat, azimuth
    ):
        from sqlalchemy import text

        clause = _proximity_form("When BOTH sides are points").replace(
            "<METERS>", "10000"
        )
        row = (
            await test_db_session.execute(
                text(
                    "WITH p AS (SELECT ST_SetSRID(ST_MakePoint(10, :lat), 4326) AS g), "
                    "a AS (SELECT g AS geom_4326 FROM p), "
                    "b AS (SELECT ST_Project(g::geography, 9990, radians(:az))"
                    "::geometry AS geom_4326 FROM p) "
                    f"SELECT {clause}, "
                    "ST_DWithin(a.geom_4326::geography, b.geom_4326::geography, 10000) "
                    "FROM a, b"
                ),
                {"lat": lat, "az": azimuth},
            )
        ).one()
        assert tuple(row) == (True, True)

    @pytest.mark.anyio
    @pytest.mark.parametrize("polygon_side", ["a", "b"])
    async def test_a_form_not_limited_to_points_keeps_a_point_beside_a_long_edge(
        self, test_db_session, polygon_side
    ):
        """On geography the polygon's top edge is a great-circle arc that bows
        north to about 60.0038, so (0, 60.003) is inside it, while on the plane
        the point is 0.003 degrees from the straight edge."""
        from sqlalchemy import text

        forms = [
            template
            for lead, template in _proximity_forms()
            if not lead.startswith("When BOTH sides are points")
        ]
        assert forms
        point = "ST_SetSRID(ST_MakePoint(0, 60.003), 4326)"
        polygon = "ST_GeomFromText('POLYGON((-1 59,1 59,1 60,-1 60,-1 59))', 4326)"
        a, b = (polygon, point) if polygon_side == "a" else (point, polygon)
        for template in forms:
            clause = template.replace("<METERS>", "100")
            kept = (
                await test_db_session.execute(
                    text(
                        f"WITH a AS (SELECT {a} AS geom_4326), "
                        f"b AS (SELECT {b} AS geom_4326) "
                        f"SELECT {clause} FROM a, b"
                    )
                )
            ).scalar_one()
            assert kept is True, template

    @pytest.mark.anyio
    async def test_the_left_join_example_probes_the_inner_index_and_keeps_unmatched_rows(
        self, test_db_session
    ):
        from sqlalchemy import text

        examples = SQL_SYSTEM_PROMPT.split("## Example Queries", 1)[1]
        start = examples.index("WITH big_cities AS (")
        sql = examples[start : examples.index("LIMIT 20;", start) + len("LIMIT 20")]
        sql = sql.replace("data.", "pg_temp.")
        try:
            for statement in (
                "CREATE TEMP TABLE cities (name text, population int, "
                "geom_4326 geometry(Point, 4326)) ON COMMIT DROP",
                "INSERT INTO cities SELECT 'c' || i, 1000000, "
                "ST_SetSRID(ST_MakePoint((i % 100) * 0.5, 10 + (i / 100) * 0.5), 4326) "
                "FROM generate_series(0, 9999) AS i",
                "CREATE INDEX ON cities USING gist (geom_4326)",
                "CREATE TEMP TABLE airports (name text, "
                "geom_4326 geometry(Point, 4326)) ON COMMIT DROP",
                "INSERT INTO airports VALUES "
                "('near', ST_Project(ST_SetSRID(ST_MakePoint(10, 20), 4326)::geography, "
                "5000, radians(90))::geometry), "
                "('far', ST_SetSRID(ST_MakePoint(10, -60), 4326))",
                "ANALYZE cities",
                "ANALYZE airports",
            ):
                await test_db_session.execute(text(statement))
            plan = (
                await test_db_session.execute(text(f"EXPLAIN (FORMAT JSON) {sql}"))
            ).scalar_one()
            rows = (await test_db_session.execute(text(sql))).all()
        finally:
            await test_db_session.rollback()

        def nodes(node):
            yield node
            for child in node.get("Plans", []):
                yield from nodes(child)

        scans = {
            n["Node Type"]
            for n in nodes(plan[0]["Plan"])
            if n.get("Relation Name") == "cities"
        }
        assert scans & {"Index Scan", "Bitmap Index Scan", "Bitmap Heap Scan"}, scans
        assert dict(rows) == {"near": 1, "far": 0}

    def test_the_prompt_limits_the_planar_test_to_points(self):
        assert (
            "When EITHER side is a line or a polygon, use the geography test alone"
            in SQL_SYSTEM_PROMPT
        )

    def test_the_prompt_tells_the_model_to_skip_the_planar_test_near_longitude_180(
        self,
    ):
        assert "near it (Fiji" in SQL_SYSTEM_PROMPT
        assert "use the geography test alone" in SQL_SYSTEM_PROMPT

    def test_the_prompt_allows_the_math_functions_its_proximity_form_uses(self):
        assert "cos, radians, abs, least and greatest are allowed" in SQL_SYSTEM_PROMPT

    def test_metric_buffers_keeps_its_own_body(self):
        proximity, buffers = SQL_SYSTEM_PROMPT.split("## Metric Buffers\n", 1)
        assert "geolens_buffer(<GEOM>, <METERS>)" in buffers.split("## ", 1)[0]
        assert "geolens_buffer" not in proximity.split("## Proximity", 1)[1]

    def test_includes_spatial_join_group_by_example(self):
        assert "GROUP BY" in self.prompt
        assert "ST_Intersects" in self.prompt

    def test_includes_user_question(self):
        assert "How many cities per country?" in self.prompt

    def test_includes_schema_context(self):
        assert self.schema in self.prompt

    def test_instructs_data_schema_prefix(self):
        assert "data." in self.prompt

    def test_instructs_geom_4326_column(self):
        assert "geom_4326" in self.prompt

    def test_includes_unit_conversion_factors(self):
        assert "4046.8564224" in self.prompt  # sq meters to acres
        assert "1609.344" in self.prompt  # meters to miles
        assert "acres" in self.prompt.lower()

    def test_includes_area_example_query(self):
        assert "total_acres" in self.prompt
        assert "ST_Area" in self.prompt

    def test_instructs_human_friendly_units(self):
        assert "human-friendly units" in self.prompt

    def test_advertised_vector_operators_pass_the_validator(self):
        """Every pgvector operator the prompt tells the model to emit
        must survive the sandbox validator. ``<#>`` fails ``sqlglot.parse``, so
        advertising it means the model's inner-product queries are rejected as
        invalid_query before they run. Scanning the prompt keeps this honest —
        re-adding an unparseable operator re-breaks the test."""
        from app.platform.sandbox.validator import validate_sql

        advertised = [op for op in ("<->", "<=>", "<#>") if op in SQL_SYSTEM_PROMPT]
        # sanity: cosine + L2 remain advertised (only <#> was dropped)
        assert "<->" in advertised and "<=>" in advertised
        for op in advertised:
            q = f"SELECT id FROM data.t ORDER BY embedding {op} '[1,2,3]'::vector LIMIT 5"
            try:
                validate_sql(q)
            except SandboxError as exc:
                pytest.fail(
                    f"prompt advertises `{op}` but the validator rejects it "
                    f"({exc.category})"
                )


# ------------------------------------------------------------------
# Tests for query_data tool integration
# ------------------------------------------------------------------


def _mock_user():
    user = MagicMock()
    user.id = "user-1"
    return user


class TestQueryDataTool:
    """Tests for _handle_query_data and its integration in _execute_chat_tool."""

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_handle_returns_structured_result(self, mock_gen, mock_exec):
        mock_gen.return_value = "SELECT count(*) FROM data.cities"
        mock_exec.return_value = SandboxResult(
            rows=[[42]], columns=["count"], row_count=1, truncated=False
        )
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "How many cities?"}, AsyncMock(), _mock_user(), layers
        )
        assert result["columns"] == ["count"]
        assert result["rows"] == [[42]]
        assert result["row_count"] == 1
        assert result["truncated"] is False

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_geometry_appended_and_stripped_from_table(self, mock_gen, mock_exec):
        """geom_4326 is appended to the executed SQL when the model
        omits it, and the raw WKB column is stripped from the tabular payload
        once the geojson is extracted."""
        import shapely

        wkb = shapely.to_wkb(shapely.Point(1, 2), hex=True)
        mock_gen.return_value = "SELECT name FROM data.cities"
        mock_exec.return_value = SandboxResult(
            rows=[["Springfield", wkb]],
            columns=["name", "geom_4326"],
            row_count=1,
            truncated=False,
        )
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "List the names and locations of cities"},
            AsyncMock(),
            _mock_user(),
            layers,
        )
        executed_sql = mock_exec.call_args.args[0]
        assert "geom_4326" in executed_sql
        # appended-geometry queries cap the fetch to the
        # overlay render budget so full geometries for discarded rows are not
        # transferred.
        assert mock_exec.call_args.kwargs.get("row_limit") == 50
        assert result["geojson"]["features"][0]["geometry"]["type"] == "Point"
        assert result["bbox"] == [1.0, 2.0, 1.0, 2.0]
        assert result["columns"] == ["name"]
        assert result["rows"] == [["Springfield"]]

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_no_row_limit_cap_when_geometry_not_appended(
        self, mock_gen, mock_exec
    ):
        """The fetch cap is scoped to the append. A query
        the model wrote with its own geometry (or SELECT *) keeps the default
        row limit, preserving the accurate row_count."""
        import shapely

        wkb = shapely.to_wkb(shapely.Point(1, 2), hex=True)
        mock_gen.return_value = "SELECT * FROM data.cities"
        mock_exec.return_value = SandboxResult(
            rows=[["Springfield", wkb]],
            columns=["name", "geom_4326"],
            row_count=1,
            truncated=False,
        )
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        await _handle_query_data(
            {"question": "everything"}, AsyncMock(), _mock_user(), layers
        )
        # SELECT * already carries geometry — nothing appended, no cap passed.
        assert mock_exec.call_args.kwargs.get("row_limit") is None

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_truncated_appended_query_recovers_true_row_count(
        self, mock_gen, mock_exec
    ):
        """When the geometry-transfer cap truncates the
        result, row_count is recovered from a geometry-free COUNT so the model
        and UI see the true total, not the render budget."""
        import shapely

        wkb = shapely.to_wkb(shapely.Point(1, 2), hex=True)
        mock_gen.return_value = "SELECT name FROM data.cities"
        capped = SandboxResult(
            rows=[["City %d" % i, wkb] for i in range(50)],
            columns=["name", "geom_4326"],
            row_count=50,
            truncated=True,
        )
        count = SandboxResult(rows=[[496]], columns=["n"], row_count=1, truncated=False)
        mock_exec.side_effect = [capped, count]
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "list every city with its location"},
            AsyncMock(),
            _mock_user(),
            layers,
        )
        # Two calls: the capped fetch, then the COUNT recovery.
        assert mock_exec.call_count == 2
        count_sql = mock_exec.call_args_list[1].args[0]
        assert count_sql.lower().startswith("select count(*)")
        assert mock_exec.call_args_list[1].kwargs.get("row_limit") == 1
        # The documented total is the true count, not the 50-row render budget.
        assert result["row_count"] == 496
        assert result["truncated"] is True

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_untruncated_appended_query_skips_count_recovery(
        self, mock_gen, mock_exec
    ):
        """The COUNT recovery only fires when the cap actually truncated —
        a small appended-geometry result issues a single query."""
        import shapely

        wkb = shapely.to_wkb(shapely.Point(1, 2), hex=True)
        mock_gen.return_value = "SELECT name FROM data.cities"
        mock_exec.return_value = SandboxResult(
            rows=[["Springfield", wkb]],
            columns=["name", "geom_4326"],
            row_count=1,
            truncated=False,
        )
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "cities"}, AsyncMock(), _mock_user(), layers
        )
        assert mock_exec.call_count == 1
        assert result["row_count"] == 1

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_geometry_append_falls_back_when_column_absent(
        self, mock_gen, mock_exec
    ):
        """A geom-only dataset (geometry_type but no
        geom_4326) makes the appended query fail; fall back to the model's
        original SQL so attribute rows still return (overlay dropped)."""
        mock_gen.return_value = "SELECT name FROM data.cities"
        original_ok = SandboxResult(
            rows=[["Springfield"]], columns=["name"], row_count=1, truncated=False
        )
        # First call (appended geom_4326) raises undefined-column; second
        # call (original SQL) succeeds.
        mock_exec.side_effect = [SandboxError("query_failed", "boom"), original_ok]
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "list cities"}, AsyncMock(), _mock_user(), layers
        )
        assert mock_exec.call_count == 2
        # The fallback ran the ORIGINAL (un-appended) SQL, no row_limit cap.
        fallback_sql = mock_exec.call_args_list[1].args[0]
        assert "geom_4326" not in fallback_sql
        assert mock_exec.call_args_list[1].kwargs.get("row_limit") is None
        assert result["columns"] == ["name"]
        assert result["rows"] == [["Springfield"]]
        assert "geojson" not in result  # overlay dropped, query still succeeded

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_model_written_geom_4326_missing_degrades_cleanly(
        self, mock_gen, mock_exec
    ):
        """When the model selects geom_4326 itself (so nothing is
        appended) on a legacy geom-only table, the missing-column error degrades
        to a clean note — there is no attribute-only fallback to retry, and the
        user must not get a generic "something went wrong"."""
        mock_gen.return_value = "SELECT name, geom_4326 FROM data.cities"
        err = SandboxError("query_failed", "Query failed")
        err.__cause__ = Exception('column "geom_4326" does not exist')
        mock_exec.side_effect = err
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "show me the cities"}, AsyncMock(), _mock_user(), layers
        )
        assert mock_exec.call_count == 1  # the model's own SQL, no retry
        assert result["category"] == "llm_cannot_answer"
        assert "spatial queries" in result["error"]
        assert "geojson" not in result

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_geom_4326_in_order_by_missing_degrades_after_retry(
        self, mock_gen, mock_exec
    ):
        """The model referenced geom_4326 only in ORDER BY, so the
        append fires (nothing geometric in the SELECT) yet BOTH the appended
        query and the attribute-only retry miss the column — degrade cleanly
        rather than propagate a generic failure."""

        def _missing():
            e = SandboxError("query_failed", "Query failed")
            e.__cause__ = Exception('column "geom_4326" does not exist')
            return e

        # KNN pattern: attribute-only SELECT, geom_4326 in ORDER BY → append fires.
        mock_gen.return_value = (
            "SELECT name FROM data.cities "
            "ORDER BY geom_4326 <-> ST_SETSRID(ST_MAKEPOINT(0, 0), 4326) LIMIT 5"
        )
        mock_exec.side_effect = [_missing(), _missing()]
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "cities nearest origin"}, AsyncMock(), _mock_user(), layers
        )
        assert mock_exec.call_count == 2  # appended attempt + attribute-only retry
        assert result["category"] == "llm_cannot_answer"
        assert "attribute columns" in result["error"]

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_qualified_geom_4326_missing_degrades(self, mock_gen, mock_exec):
        """overlay/intersect queries alias the
        geometry column (`a.geom_4326`), so Postgres reports the miss WITHOUT
        quotes and WITH the qualifier — `column a.geom_4326 does not exist`.
        This qualified form (the primary #560 case) must still degrade cleanly,
        not just the unqualified `column "geom_4326" does not exist`."""
        mock_gen.return_value = "SELECT a.name, a.geom_4326 FROM data.cities AS a"
        err = SandboxError("query_failed", "Query failed")
        err.__cause__ = Exception("column a.geom_4326 does not exist")
        mock_exec.side_effect = err
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _handle_query_data(
            {"question": "map the cities"}, AsyncMock(), _mock_user(), layers
        )
        assert mock_exec.call_count == 1
        assert result["category"] == "llm_cannot_answer"
        assert "spatial queries" in result["error"]

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_other_missing_column_is_not_mis_degraded(self, mock_gen, mock_exec):
        """A DIFFERENT undefined column must surface
        the normal failure, not the geometry-degrade note — even though the DB
        error echoes the SQL text (which contains geom_4326). Detection matches
        the exact `column "geom_4326" does not exist` phrase, not the tokens
        `geom_4326` and `does not exist` scattered across the message."""
        mock_gen.return_value = "SELECT bad_col, geom_4326 FROM data.cities"
        err = SandboxError("query_failed", "Query failed")
        err.__cause__ = Exception(
            'column "bad_col" does not exist\n'
            "[SQL: SELECT bad_col, geom_4326 FROM data.cities]"
        )
        mock_exec.side_effect = err
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        with pytest.raises(SandboxError):
            await _handle_query_data(
                {"question": "show me the cities"}, AsyncMock(), _mock_user(), layers
            )
        assert mock_exec.call_count == 1  # no false retry, no degrade

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_non_appended_failure_does_not_retry(self, mock_gen, mock_exec):
        """A failure on a query with no appended geometry propagates (no
        fallback double-run)."""
        mock_gen.return_value = "SELECT * FROM data.cities"  # star → no append
        mock_exec.side_effect = SandboxError("query_timeout", "slow")
        layers = [_make_layer(column_info=[{"name": "name", "type": "text"}])]
        result = await _execute_chat_tool(
            "query_data",
            {"question": "everything"},
            AsyncMock(),
            _mock_user(),
            set(),
            layers,
            port=_default_port,
        )
        # SandboxError caught by _execute_chat_tool → friendly message, one call.
        assert mock_exec.call_count == 1
        assert result["category"] == "query_timeout"

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_rows_truncated_to_50(self, mock_gen, mock_exec):
        mock_gen.return_value = "SELECT * FROM data.cities"
        mock_exec.return_value = SandboxResult(
            rows=[[i] for i in range(100)],
            columns=["id"],
            row_count=100,
            truncated=False,
        )
        layers = [_make_layer()]
        result = await _handle_query_data(
            {"question": "All cities"}, AsyncMock(), _mock_user(), layers
        )
        assert len(result["rows"]) == 50
        assert result["row_count"] == 100

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_sandbox_error_returns_error_dict(self, mock_gen, mock_exec):
        mock_gen.return_value = "DROP TABLE cities"
        mock_exec.side_effect = SandboxError("invalid_query", "Only SELECT allowed")
        result = await _execute_chat_tool(
            "query_data",
            {"question": "drop it"},
            AsyncMock(),
            _mock_user(),
            set(),
            [_make_layer()],
            port=_default_port,
        )
        assert (
            result["error"]
            == "I couldn't generate a valid query for that. Try rephrasing your question."
        )
        assert result["category"] == "invalid_query"

    @pytest.mark.asyncio
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_llm_failure_returns_generic_error(self, mock_gen):
        mock_gen.side_effect = RuntimeError("LLM unreachable")
        result = await _execute_chat_tool(
            "query_data",
            {"question": "anything"},
            AsyncMock(),
            _mock_user(),
            set(),
            [_make_layer()],
            port=_default_port,
        )
        assert result["error"] == "Could not generate or execute query"

    @pytest.mark.asyncio
    @patch(
        "app.processing.ai.chat_service.validate_and_execute", new_callable=AsyncMock
    )
    @patch("app.processing.ai.chat_service.generate_sql", new_callable=AsyncMock)
    async def test_execute_chat_tool_dispatches_query_data(self, mock_gen, mock_exec):
        mock_gen.return_value = "SELECT 1"
        mock_exec.return_value = SandboxResult(
            rows=[[1]], columns=["col"], row_count=1, truncated=False
        )
        result = await _execute_chat_tool(
            "query_data",
            {"question": "test"},
            AsyncMock(),
            _mock_user(),
            set(),
            [_make_layer()],
            port=_default_port,
        )
        assert "columns" in result
        assert "rows" in result


class TestToolDefinitions:
    """Tests for query_data in tool definition lists."""

    def test_query_data_in_anthropic_tools(self):
        tool = next(
            (t for t in CHAT_TOOLS_ANTHROPIC if t["name"] == "query_data"), None
        )
        assert tool is not None
        assert "description" in tool
        assert "input_schema" in tool
        assert "question" in tool["input_schema"]["properties"]

    def test_query_data_in_openai_tools(self):
        # CHAT_TOOLS_OPENAI removed (callers pass Anthropic shape;
        # provider converts internally). Derive OpenAI format algorithmically.
        chat_tools_openai = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in CHAT_TOOLS_ANTHROPIC
        ]
        tool = next(
            (t for t in chat_tools_openai if t["function"]["name"] == "query_data"),
            None,
        )
        assert tool is not None
        assert tool["type"] == "function"


class TestSystemPromptQueryData:
    """Tests for query_data routing guidance in system prompt."""

    def test_system_prompt_includes_query_data_guidance(self):
        layer = _make_layer(column_info=[{"name": "name", "type": "text"}])
        prompt = build_chat_system_prompt([layer])
        assert "query_data" in prompt
        assert "QUESTION" in prompt
        assert "CHANGE" in prompt


class TestToolLabel:
    """Tests for tool_label() which maps tool names to UI labels."""

    @pytest.mark.parametrize(
        "tool_name,expected",
        [
            ("query_data", "Querying data..."),
            ("search_datasets", "Searching datasets..."),
            ("set_filter", "Applying filter..."),
            ("set_style", "Changing style..."),
            ("set_data_driven_style", "Building data-driven style..."),
            ("set_label", "Configuring labels..."),
            ("toggle_visibility", "Toggling visibility..."),
            ("remove_layer", "Removing layer..."),
            ("add_layer", "Adding layer..."),
            ("set_opacity", "Adjusting opacity..."),
            ("get_dataset_details", "Fetching dataset details..."),
        ],
    )
    def test_known_tool_label(self, tool_name: str, expected: str):
        """Every registered tool has its canonical label."""
        assert tool_label(tool_name) == expected

    def test_unknown_tool_falls_back_to_running_template(self):
        """Unknown tools return a generic 'Running X...' label."""
        assert tool_label("something_new") == "Running something_new..."
        assert tool_label("") == "Running ..."
