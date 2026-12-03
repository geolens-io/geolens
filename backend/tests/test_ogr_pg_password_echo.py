"""A PG: connection string GDAL echoes on failure reaches no import log and no export error."""

from __future__ import annotations

import pytest
import structlog

from app.processing.ingest import ogr
from app.processing.ingest.ogr import IngestionError, scrub_pg_destination_echo

pytestmark = pytest.mark.anyio

# GDAL masks only the first word of a quoted password, as 3.10 and 3.13 print
# it when the destination connection fails; a password may also hold a newline.
_TAIL = "tailsecret"
_PREAMBLE = (
    b"ERROR 1: PQconnectdb failed.\n"
    b'connection to server at "127.0.0.1", port 1 failed: Connection refused\n'
)
_SPACE_ECHO = (
    b"ERROR 1: PostgreSQL driver failed to create "
    b"PG:host=127.0.0.1 port=1 dbname=x user=u password=XX tailsecret'\n"
)
_NEWLINE_ECHO = (
    b"ERROR 1: PostgreSQL driver failed to create "
    b"PG:host=127.0.0.1 port=1 dbname=x user=u password=XX beta\ntailsecret'\n"
)
_EXPORT_STDERR = (
    b"ERROR 1: PQconnectdb failed.\n"
    b"ERROR 1: Unable to open datasource `PG:host=127.0.0.1 port=1 dbname=x "
    b"user=u password=XX tailsecret'' with the following drivers.\n"
    b"  -> 'GeoJSON'\n"
)
_GEOJSON = (
    b'{"type":"FeatureCollection","features":[{"type":"Feature",'
    b'"properties":{"name":"a"},"geometry":{"type":"Point","coordinates":[1,2]}}]}'
)


@pytest.mark.parametrize("echo", [_SPACE_ECHO, _NEWLINE_ECHO], ids=["space", "newline"])
async def test_a_failed_file_import_logs_no_part_of_the_password(
    monkeypatch, tmp_path, echo
):
    source = tmp_path / "points.geojson"
    source.write_bytes(_GEOJSON)

    async def _run(cmd, env, point_type):
        return 1, _PREAMBLE + echo

    monkeypatch.setattr(ogr, "_run_file_ogr2ogr", _run)

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(IngestionError):
            await ogr.run_ogr2ogr(
                str(source),
                "points",
                "PG:host=127.0.0.1 port=1 dbname=x user=u password='a tailsecret'",
                geometry_type="Point",
                schema="data",
                original_filename="points.geojson",
            )

    [failed] = [log for log in logs if log["event"] == "ogr2ogr failed"]
    assert (
        failed["stderr"]
        == (_PREAMBLE + b"ERROR 1: PostgreSQL driver failed to create PG:***").decode()
    )
    assert _TAIL not in repr(logs)


def test_text_with_no_echo_is_unchanged():
    text = "ERROR 1: PQconnectdb failed.\nWarning 1: EPSG:4326 assumed"

    assert scrub_pg_destination_echo(text) == text


def test_a_pg_inside_a_socket_path_keeps_the_diagnostic():
    diagnostic = (
        'ERROR 1: connection to server on socket "/absent-socket/PG:archive/'
        '.s.PGSQL.5432" failed: No such file or directory\n'
    )
    echo = "ERROR 1: Unable to open datasource `PG:host=/absent-socket/PG:archive "
    text = f"{diagnostic}{echo}password=XX tailsecret''\n"

    assert scrub_pg_destination_echo(text) == (
        f"{diagnostic}ERROR 1: Unable to open datasource `PG:***"
    )


async def test_a_failed_export_raises_without_the_password(monkeypatch, tmp_path):
    from app.processing.export import ogr as export_ogr
    from app.processing.export.ogr import ExportError, run_ogr2ogr_export

    class _Proc:
        returncode = 1

    async def _spawn(*args, **kwargs):
        return _Proc()

    async def _communicate(*args, **kwargs):
        return b"", _EXPORT_STDERR

    monkeypatch.setattr(export_ogr.asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(export_ogr, "_communicate_with_timeout", _communicate)

    with pytest.raises(ExportError) as exc_info:
        await run_ogr2ogr_export(
            "roads",
            str(tmp_path / "out.geojson"),
            "GeoJSON",
            schema="data",
            format_key="geojson",
        )

    assert str(exc_info.value) == (
        "ogr2ogr export failed (exit 1): ERROR 1: PQconnectdb failed.\n"
        "ERROR 1: Unable to open datasource `PG:***"
    )
