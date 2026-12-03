"""A VRT build fails, naming the member, when gdalbuildvrt would leave one out."""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest
import rasterio
from affine import Affine
from rasterio.transform import from_bounds

from app.processing.raster.vrt import VrtMemberRejected, build_vrt

pytestmark = pytest.mark.skipif(
    shutil.which("gdalbuildvrt") is None, reason="needs gdalbuildvrt"
)


def _tif(
    path: Path,
    *,
    west: float = 0.0,
    epsg: int = 4326,
    bands: int = 1,
    palette: bool = False,
) -> str:
    size = 1.0 if epsg == 4326 else 100_000.0
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=32,
        height=32,
        count=bands,
        dtype="uint8",
        crs=f"EPSG:{epsg}",
        transform=from_bounds(west, 0, west + size, size, 32, 32),
    ) as dst:
        dst.write(np.ones((bands, 32, 32), dtype="uint8"))
        if palette:
            dst.write_colormap(1, {0: (0, 0, 0, 255), 1: (255, 0, 0, 255)})
    return str(path)


@pytest.mark.parametrize(
    "vrt_type,member,reason",
    [
        ("mosaic", {"palette": True}, "a different band color interpretation"),
        ("mosaic", {"epsg": 3857}, "a different coordinate reference system"),
        ("mosaic", {"bands": 3}, "a different number of bands"),
        ("band_stack", {"epsg": 3857}, "a different coordinate reference system"),
    ],
)
def test_a_member_gdalbuildvrt_would_skip_fails_the_build(
    tmp_path, vrt_type, member, reason
) -> None:
    members = [
        _tif(tmp_path / "a.tif"),
        _tif(tmp_path / "b.tif", west=1.0),
        _tif(tmp_path / "c.tif", west=2.0, **member),
    ]

    with pytest.raises(VrtMemberRejected) as exc_info:
        build_vrt(
            vrt_type,
            members,
            str(tmp_path / "out.vrt"),
            "finest",
            member_names=["first", "second", "third"],
        )

    message = str(exc_info.value)
    assert message == (
        f"The VRT was not built: member third has {reason} from the first member."
    )
    assert str(tmp_path) not in message


def test_an_odd_first_member_is_the_one_named(tmp_path) -> None:
    members = [
        _tif(tmp_path / "a.tif", palette=True),
        _tif(tmp_path / "b.tif", west=1.0),
        _tif(tmp_path / "c.tif", west=2.0),
    ]

    with pytest.raises(VrtMemberRejected) as exc_info:
        build_vrt(
            "mosaic",
            members,
            str(tmp_path / "out.vrt"),
            "finest",
            member_names=["first", "second", "third"],
        )

    assert str(exc_info.value) == (
        "The VRT was not built: member first has a different band color "
        "interpretation from members second, third."
    )


def _write(path: Path, transform, size: int = 8, **options) -> str:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=size,
        height=size,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=transform,
        **options,
    ) as dst:
        dst.write(np.ones((1, size, size), dtype="uint8"))
        if "nbits" in options or options.get("photometric") == "palette":
            dst.write_colormap(1, {0: (0, 0, 0, 255), 1: (255, 0, 0, 255)})
    return str(path)


def _rejection(tmp_path, members, strategy="finest") -> str:
    with pytest.raises(VrtMemberRejected) as exc_info:
        build_vrt(
            "mosaic",
            members,
            str(tmp_path / "out.vrt"),
            strategy,
            member_names=["first", "second", "third"][: len(members)],
        )
    return str(exc_info.value)


def test_members_rejected_on_their_own_are_each_named(tmp_path) -> None:
    members = [
        _write(tmp_path / "north_up.tif", Affine(0.125, 0, 0, 0, -0.125, 1)),
        _write(tmp_path / "south_up_1.tif", Affine(0.125, 0, 1, 0, 0.125, 0)),
        _write(tmp_path / "south_up_2.tif", Affine(0.125, 0, 2, 0, 0.125, 0)),
    ]

    assert _rejection(tmp_path, members) == (
        "The VRT was not built: member second is stored south-up; member third "
        "is stored south-up."
    )


def test_color_tables_of_different_sizes_name_the_member(tmp_path) -> None:
    members = [
        _write(
            tmp_path / "byte.tif", from_bounds(0, 0, 1, 1, 8, 8), photometric="palette"
        ),
        _write(tmp_path / "nibble.tif", from_bounds(1, 0, 2, 1, 8, 8), nbits=4),
        _write(
            tmp_path / "byte2.tif", from_bounds(2, 0, 3, 1, 8, 8), photometric="palette"
        ),
    ]

    assert _rejection(tmp_path, members) == (
        "The VRT was not built: member second has a different color table from "
        "the first member."
    )


def test_a_member_the_resolution_rounds_away_fails_the_build(tmp_path) -> None:
    members = [
        _write(tmp_path / "coarse.tif", from_bounds(0, 0, 4, 4, 4, 4), size=4),
        _write(tmp_path / "fine.tif", from_bounds(4, 0, 4.2, 0.2, 10, 10), size=10),
    ]

    assert _rejection(tmp_path, members, "coarsest") == (
        "The VRT was not built: member second would be left out of it, as a "
        "member smaller than one pixel at the chosen resolution is."
    )


def test_a_member_that_cannot_be_opened_fails_the_build(tmp_path) -> None:
    members = [_tif(tmp_path / "a.tif"), str(tmp_path / "gone.tif")]

    with pytest.raises(VrtMemberRejected) as exc_info:
        build_vrt(
            "mosaic",
            members,
            str(tmp_path / "out.vrt"),
            "finest",
            member_names=["first", "second"],
        )

    assert str(exc_info.value) == (
        "The VRT was not built: member second could not be opened."
    )


def test_members_that_differ_only_in_resolution_and_nodata_still_build(
    tmp_path,
) -> None:
    fine = tmp_path / "fine.tif"
    with rasterio.open(
        fine,
        "w",
        driver="GTiff",
        width=64,
        height=64,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        nodata=0,
        transform=from_bounds(1, 0, 2, 1, 64, 64),
    ) as dst:
        dst.write(np.ones((1, 64, 64), dtype="uint8"))
    out = tmp_path / "out.vrt"

    build_vrt("mosaic", [_tif(tmp_path / "a.tif"), str(fine)], str(out), "finest")

    assert out.read_text().count("<SourceFilename") == 2
