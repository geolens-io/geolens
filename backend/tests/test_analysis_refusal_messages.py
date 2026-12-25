"""The analysis refusals still match the frontend's translation table."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.modules.catalog.datasets.api.router_analysis import (
    _reject_generated_column_collision,
    _validate_dissolve_by_field,
    _validate_intersect_columns,
    _validate_join_fields,
)
from app.platform.sandbox.executor import _handle_execution_error
from app.platform.sandbox.schemas import SandboxError

ERROR_MAP = Path(__file__).resolve().parents[2] / "frontend/src/lib/error-map.ts"


def _layer(*names: str, type_: str = "text") -> SimpleNamespace:
    return SimpleNamespace(column_info=[{"name": n, "type": type_} for n in names])


REFUSALS = {
    "errors.analysisUnknownDissolveColumn": (
        "zone",
        lambda: _validate_dissolve_by_field(_layer("name"), "zone"),
    ),
    "errors.analysisUnknownJoinColumn": (
        "zone",
        lambda: _validate_join_fields(_layer("a"), _layer("b"), ["zone"]),
    ),
    "errors.analysisSharedColumn": (
        "globalid",
        lambda: _validate_intersect_columns(_layer("globalid"), _layer("globalid")),
    ),
    "errors.analysisSourceColumnTaken": (
        "area_m2",
        lambda: _reject_generated_column_collision(_layer("area_m2"), ["area_m2"]),
    ),
    "errors.analysisSourceColumnTaken by_field": (
        "source_count",
        lambda: _validate_dissolve_by_field(_layer("source_count"), "source_count"),
    ),
    "errors.analysisOverlayColumnTaken": (
        "source_gid",
        lambda: _validate_intersect_columns(_layer("a"), _layer("source_gid")),
    ),
    "errors.analysisReservedColumn": (
        "_gl_x",
        lambda: _validate_intersect_columns(_layer("a"), _layer("_gl_x")),
    ),
    "errors.analysisJoinColumnTwice": (
        "join_count",
        lambda: _validate_join_fields(_layer("a"), _layer("count"), ["count"]),
    ),
    "errors.analysisColumnNotGroupable": (
        "props",
        lambda: _validate_dissolve_by_field(_layer("props", type_="json"), "props"),
    ),
}


def test_the_timeout_matches_the_frontend_table():
    if not ERROR_MAP.is_file():
        pytest.skip("frontend tree not present in this checkout")
    with pytest.raises(SandboxError) as exc:
        _handle_execution_error(Exception("statement timeout"), "SELECT 1")
    assert (
        f"'{exc.value.user_message}': 'errors.analysisTimedOut'"
        in ERROR_MAP.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("case", REFUSALS)
def test_the_refusal_matches_the_frontend_table(case):
    if not ERROR_MAP.is_file():
        pytest.skip("frontend tree not present in this checkout")
    table = ERROR_MAP.read_text(encoding="utf-8").split(
        "const ANALYSIS_COLUMN_REFUSALS", 1
    )[1]
    rows = re.findall(r"^  \[/(.+)/, '(errors\.\w+)'", table.split("\n];")[0], re.M)
    column, refuse = REFUSALS[case]

    with pytest.raises(HTTPException) as exc:
        refuse()

    matches = [
        (key, match.group(2))
        for pattern, key in rows
        if (match := re.match(pattern, exc.value.detail))
    ]
    assert matches == [(case.split(" ")[0], column)]
