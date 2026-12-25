"""A KMZ keeps the attributes of its placemarks in folders, through every route."""

import json
import shutil
import subprocess
import zipfile

import pytest
from sqlalchemy import text

from app.processing.ingest.ogr import _resolve_source_path, run_ogrinfo_preview
from app.processing.ingest.validation import UnsafeUploadError
from tests.test_gdal_local_read_egress import listener  # noqa: F401 -- fixture
from tests.test_reupload_geometry_columns import (  # noqa: F401 -- fixture
    _Harness,
    harness,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]


def _placemark(owner: str) -> str:
    return (
        '<Placemark><ExtendedData><SchemaData schemaUrl="#s">'
        f'<SimpleData name="owner">{owner}</SimpleData></SchemaData></ExtendedData>'
        "<Point><coordinates>1,2</coordinates></Point></Placemark>"
    )


def _folder(name: str, *content: str) -> str:
    return f"<Folder><name>{name}</name>{''.join(content)}</Folder>"


def _link(href: str) -> str:
    return f"<NetworkLink><Link><href>{href}</href></Link></NetworkLink>"


def _document(*content: str) -> str:
    return (
        '<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
        '<Schema name="s" id="s"><SimpleField type="string" name="owner"/></Schema>'
        f"{''.join(content)}</Document></kml>"
    )


def _kmz(path, **members: str):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


_LOTS = _document(_folder("Lots", _placemark("Kim")))


@pytest.mark.parametrize(
    "members",
    [
        {"doc.kml": _LOTS},
        {"files/doc.kml": _LOTS},
        {"images/a.png": "x", "My lots é.kml": _LOTS},
        {"other.kml": _document(_folder("Other", _placemark("no"))), "DOC.KML": _LOTS},
        {"__MACOSX/._doc.kml": "x", "doc.kml": _LOTS},
        {"doc.kml": _document(_folder("Out", _folder("Lots", _placemark("Kim"))))},
    ],
    ids=["root", "in-folder", "first-kml", "doc-wins", "macosx", "nested"],
)
async def test_the_root_document_is_read_with_its_attributes(tmp_path, members):
    info = await run_ogrinfo_preview(
        str(_kmz(tmp_path / "in.kmz", **members)), layer_name="Lots"
    )
    assert info["feature_count"] == 1
    assert [r["owner"] for r in info["sample_rows"]] == ["Kim"]


async def test_two_folders_are_offered_as_two_layers(tmp_path):
    path = _kmz(
        tmp_path / "in.kmz",
        **{
            "doc.kml": _document(
                _folder("Lots", _placemark("Kim")), _folder("Wells", _placemark("Lee"))
            )
        },
    )
    info = await run_ogrinfo_preview(str(path))
    assert {layer["name"] for layer in info["all_layers"]} >= {"Lots", "Wells"}
    for layer, owner in (("Lots", "Kim"), ("Wells", "Lee")):
        rows = (await run_ogrinfo_preview(str(path), layer_name=layer))["sample_rows"]
        assert [row["owner"] for row in rows] == [owner]


async def test_a_kmz_that_links_to_its_own_members_still_reads_them(tmp_path):
    """GDAL, and GeoLens's KMZ export, keep each layer in a member of its own."""
    source = tmp_path / "in.geojson"
    feature = {
        "type": "Feature",
        "properties": {"owner": "Kim"},
        "geometry": {"type": "Point", "coordinates": [1, 2]},
    }
    source.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
    path = tmp_path / "out.kmz"
    subprocess.run(
        ["ogr2ogr", "-f", "LIBKML", path, source, "-nln", "lots"],
        check=True,
        capture_output=True,
    )
    info = await run_ogrinfo_preview(str(path))
    assert info["feature_count"] == 1
    assert info["sample_rows"][0]["owner"] == "Kim"


async def test_a_remote_network_link_is_never_requested(tmp_path, listener):  # noqa: F811
    document = _document(
        _folder("Lots", _placemark("Kim")), _link(f"{listener.url}/more.kml")
    )
    info = await run_ogrinfo_preview(
        str(_kmz(tmp_path / "in.kmz", **{"doc.kml": document})), layer_name="Lots"
    )
    assert info["sample_rows"][0]["owner"] == "Kim"
    assert listener.hits == []


@pytest.mark.parametrize("name", ["../doc.kml", "a/../../doc.kml", "..\\doc.kml"])
def test_a_member_name_that_climbs_is_not_put_in_the_path(tmp_path, name):
    path = str(_kmz(tmp_path / "in.kmz", **{name: _LOTS}))
    assert _resolve_source_path(path) == path


async def test_a_kmz_is_still_checked_like_a_zip(tmp_path):
    path = _kmz(
        tmp_path / "in.kmz",
        **{"doc.kml": _LOTS, "a.bin": "<OGRVRTDataSource></OGRVRTDataSource>"},
    )
    with pytest.raises(UnsafeUploadError):
        await run_ogrinfo_preview(str(path))


async def test_import_and_replacement_keep_the_attributes(
    harness: _Harness,  # noqa: F811
):
    async def owners():
        rows = await harness.session.execute(
            text(f"SELECT owner FROM data.{dataset.table_name} ORDER BY owner")  # noqa: S608
        )
        return rows.scalars().all()

    dataset = await harness.first_import(
        _kmz(harness.tmp_path / "a.kmz", **{"doc.kml": _LOTS}), layer_name="Lots"
    )
    assert await owners() == ["Kim"]
    more = _document(_folder("Lots", _placemark("Kim"), _placemark("Lee")))
    await harness.replace(
        dataset,
        _kmz(harness.tmp_path / "b.kmz", **{"doc.kml": more}),
        {"layer_name": "Lots"},
    )
    assert await owners() == ["Kim", "Lee"]
