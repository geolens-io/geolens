"""A Shapefile export keeps text and column names in any script."""

import json
import shutil
import subprocess
import uuid
import zipfile

import pytest
from sqlalchemy import text

from app.core.failure_reason import redact_failure_reason
from app.processing.export import service as export_service
from app.processing.export.ogr import ExportError
from app.processing.ingest import ogr

pytestmark = [
    pytest.mark.skipif(
        shutil.which("ogr2ogr") is None,
        reason="ogr2ogr binary not available on host (runs in backend Docker image / CI)",
    ),
    pytest.mark.requires_ogr2ogr,
]

# Column -> (type, value). The Chinese names differ only past the 10 bytes a
# Shapefile keeps, and one of them is short enough to be kept as it is.
_COLUMNS = {
    "greek": ("text", "Αθήνα"),
    "chinese": ("varchar(5)", "北京市"),
    "accent": ("text", "Łódź é"),
    "long_text": ("text", "a" + "é" * 200),
    "名称名称名称": ("text", "first"),
    "名称名称不同": ("text", "second"),
    "名称名": ("text", "short"),
    "Ονομασία": ("text", "greek name"),
    "population_2010": ("integer", 1),
    "population_2020": ("integer", 2),
}


@pytest.fixture
async def exported(test_db_session, monkeypatch, tmp_path):
    """The columns and values GDAL reads back from the exported ZIP."""
    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = f"exp_shp_{uuid.uuid4().hex[:12]}"
    columns = ", ".join(f'"{name}" {kind}' for name, (kind, _) in _COLUMNS.items())
    names = ", ".join(f'"{name}"' for name in _COLUMNS)
    binds = {f"v{i}": value for i, (_, value) in enumerate(_COLUMNS.values())}
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{table} (gid serial PRIMARY KEY, {columns}, "
            "geom geometry(Point, 4326))"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{table} ({names}, geom) VALUES "
            f"({', '.join(f':{b}' for b in binds)}, "
            "ST_SetSRID(ST_MakePoint(1, 2), 4326))"
        ).bindparams(**binds)
    )
    await test_db_session.commit()
    try:
        path, _, _ = await export_service.export_dataset(
            table, "Places", "shp", schema="data"
        )
        read = subprocess.run(
            ["ogr2ogr", "-f", "GeoJSON", "/vsistdout/", f"/vsizip/{path}/export.shp"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        [feature] = json.loads(read.stdout.decode())["features"]
        yield path, feature["properties"]
    finally:
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
        await test_db_session.commit()


@pytest.mark.anyio
async def test_text_reads_back_in_every_script(exported):
    path, properties = exported
    assert properties["greek"] == "Αθήνα"
    assert properties["chinese"] == "北京市"
    assert properties["accent"] == "Łódź é"
    with zipfile.ZipFile(path) as archive:
        assert archive.read("export.cpg").strip() == b"UTF-8"
        dbf = archive.read("export.dbf")
    for value in ("Αθήνα", "北京市", "Łódź é"):
        assert value.encode() in dbf


@pytest.mark.anyio
async def test_the_exported_file_imports_with_the_same_text(exported, test_db_session):
    path, _ = exported
    info = await ogr.run_ogrinfo(path)
    table = f"imp_shp_{uuid.uuid4().hex[:12]}"
    try:
        await ogr.run_ogr2ogr(
            path,
            table,
            ogr.build_pg_conn_str(),
            source_srid=info.get("srid"),
            geometry_type=info.get("geometry_type"),
            schema="data",
        )
        rows = await test_db_session.execute(
            text(f"SELECT greek, chinese, accent FROM data.{table}")
        )
        assert [tuple(row) for row in rows] == [("Αθήνα", "北京市", "Łódź é")]
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
        await test_db_session.commit()


@pytest.mark.anyio
async def test_long_text_is_cut_between_characters(exported):
    _, properties = exported
    assert properties["long_text"] == "a" + "é" * 126
    assert len(properties["long_text"].encode()) <= 254


@pytest.mark.anyio
async def test_shortened_column_names_are_whole_and_unique(exported):
    _, properties = exported
    named = {value: name for name, value in properties.items()}
    assert named["short"] == "名称名"
    assert named["first"].startswith("名称")
    assert named["second"].startswith("名称")
    assert named["greek name"] == "Ονομα"
    assert (named[1], named[2]) == ("population", "populati_1")
    assert len(properties) == len(_COLUMNS)
    assert all(len(name.encode()) <= 10 for name in properties)


@pytest.mark.anyio
async def test_a_failed_export_with_a_cut_column_name_gives_the_reason(
    test_db_session, monkeypatch, tmp_path
):
    """A Shapefile holds one geometry type, so a point and a line fail together."""
    monkeypatch.setattr(export_service.settings, "upload_staging_dir", str(tmp_path))
    table = f"exp_shp_{uuid.uuid4().hex[:12]}"
    await test_db_session.execute(
        text(
            f'CREATE TABLE data.{table} (gid serial PRIMARY KEY, "名称名称甲" text, '
            "geom geometry(Geometry, 4326))"
        )
    )
    await test_db_session.execute(
        text(
            f'INSERT INTO data.{table} (geom, "名称名称甲") VALUES '
            "(ST_SetSRID(ST_MakePoint(1, 2), 4326), :cell), "
            "(ST_GeomFromText('LINESTRING(0 0, 1 1)', 4326), NULL)"
        ),
        {"cell": "first line\n" + "second line " * 30},
    )
    await test_db_session.commit()
    try:
        with pytest.raises(ExportError) as failure:
            await export_service.export_dataset(table, "Mixed", "shp", schema="data")
        # What the log keeps: GDAL warns about the cut name and text before it fails.
        logged = redact_failure_reason(str(failure.value))
        assert "non-point" in logged and "second line" not in logged
    finally:
        await test_db_session.execute(text(f"DROP TABLE IF EXISTS data.{table}"))
        await test_db_session.commit()
