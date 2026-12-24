"""What a preview says about a geodatabase's attachment tables, on every path it can read by."""

import asyncio
import json
import shutil
import subprocess
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from app.processing.ingest import ogr
from tests.test_import_commit_admission import _staged_upload
from tests.test_file_replacement_review import _gpkg

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
]


def _geodatabase(tmp_path, *layers: str) -> str:
    source = tmp_path / "source.geojson"
    source.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "a"},
                        "geometry": {"type": "Point", "coordinates": [1, 2]},
                    }
                ],
            }
        )
    )
    folder = tmp_path / "survey.gdb"
    for position, layer in enumerate(layers):
        update = ["-update"] if position else []
        subprocess.run(
            ["ogr2ogr", "-f", "OpenFileGDB", *update, folder, source, "-nln", layer],
            check=True,
            capture_output=True,
        )
    path = tmp_path / "survey.gdb.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for member in folder.iterdir():
            archive.write(member, f"survey.gdb/{member.name}")
    return str(path)


@pytest.fixture
def failing(monkeypatch):
    """Make every ogrinfo call that passes the given flag fail."""
    spawn = asyncio.create_subprocess_exec

    def arm(flag: str) -> None:
        async def fake(*cmd, **kwargs):
            return await spawn(*(("false",) if flag in cmd else cmd), **kwargs)

        monkeypatch.setattr(ogr.asyncio, "create_subprocess_exec", fake)

    return arm


@pytest.mark.parametrize(
    ("failing_flag", "layer", "expected"),
    [
        (None, None, True),
        (None, "sites", True),
        ("-features", None, True),
        ("-features", "sites", None),
        ("-json", None, None),
        ("-json", "sites", None),
    ],
)
async def test_a_geodatabase_with_attachment_tables(
    tmp_path, failing, failing_flag, layer, expected
):
    path = _geodatabase(tmp_path, "sites", "sites__ATTACH")
    if failing_flag:
        failing(failing_flag)

    info = await ogr.run_ogrinfo_preview(path, layer_name=layer)

    assert info["attachments_omitted"] is expected


async def test_a_geodatabase_without_attachment_tables_omits_nothing(tmp_path):
    path = _geodatabase(tmp_path, "sites", "roads")

    info = await ogr.run_ogrinfo_preview(path)

    assert info["attachments_omitted"] is False


@pytest.mark.parametrize("failing_flag", [None, "-features", "-json"])
async def test_another_format_is_never_unknown(tmp_path, failing, failing_flag):
    path = _gpkg(tmp_path, "two_layers.gpkg", {"name": "n"})
    if failing_flag:
        failing(failing_flag)

    info = await ogr.run_ogrinfo_preview(str(path), layer_name="other")

    assert info["attachments_omitted"] is False


@pytest.fixture
def scripted(monkeypatch):
    """Run ogrinfo's JSON and text calls through the given shell scripts."""
    spawn = asyncio.create_subprocess_exec

    def arm(as_json: str, as_text: str = "exit 1") -> None:
        async def fake(*cmd, **kwargs):
            script = as_json if "-json" in cmd else as_text
            return await spawn("bash", "-c", script, *cmd, **kwargs)

        monkeypatch.setattr(ogr.asyncio, "create_subprocess_exec", fake)

    return arm


@pytest.mark.parametrize("read", [ogr.run_ogrinfo, ogr.run_ogrinfo_preview])
@pytest.mark.parametrize(
    ("driver", "expected"), [("OpenFileGDB", None), ("GPKG", False)]
)
async def test_an_answer_without_layers(tmp_path, scripted, read, driver, expected):
    path = _geodatabase(tmp_path, "sites")
    scripted(f"""echo '{{"driverShortName": "{driver}", "layers": []}}'""")

    info = await read(path)

    assert info["attachments_omitted"] is expected


NO_DRIVER_TEXT = """"$0" "$@" | grep -v "using driver\""""
NO_DRIVER_JSON = """"$0" "$@" | sed 's/"driverShortName"/"other"/'"""


@pytest.mark.parametrize("read", [ogr.run_ogrinfo, ogr.run_ogrinfo_preview])
@pytest.mark.parametrize(
    "scripts",
    [("exit 1", NO_DRIVER_TEXT), (NO_DRIVER_JSON,)],
    ids=["text", "json"],
)
@pytest.mark.parametrize("layer", [None, "sites"])
async def test_a_report_without_a_driver_is_unknown_only_where_a_geodatabase_can_be(
    tmp_path, scripted, read, scripts, layer
):
    archive = _geodatabase(tmp_path, "sites", "sites__ATTACH")
    plain = tmp_path / "source.geojson"
    layer_of_plain = layer and "source"
    scripted(*scripts)

    unknown = await read(archive, layer_name=layer)
    known = await read(str(plain), layer_name=layer_of_plain)

    assert unknown["attachments_omitted"] is None
    assert known["attachments_omitted"] is False


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        ({"attachments_omitted": True}, True),
        ({"attachments_omitted": False}, False),
        ({"attachments_omitted": None}, None),
        ({}, None),
    ],
)
async def test_the_preview_response_carries_it(
    client, admin_auth_header, test_db_session, read, expected
):
    job_id, _ = await _staged_upload(test_db_session)
    info = {
        "srid": 4326,
        "geometry_type": "Point",
        "layer_name": "sites",
        "feature_count": 1,
        "columns": [],
        "sample_rows": [],
        "all_layers": None,
        **read,
    }

    with patch(
        "app.processing.ingest.router.run_ogrinfo_preview", AsyncMock(return_value=info)
    ):
        reply = await client.post(
            f"/ingest/preview/{job_id}", headers=admin_auth_header
        )

    assert reply.status_code == 200, reply.text
    assert reply.json()["attachments_omitted"] is expected
