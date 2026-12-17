"""ArcGIS StoryMap /data -> GeoLens story chapters, and GIF first frames."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from geolens_cli import arcgis_story_convert as convert
from geolens_cli.arcgis_story_images import gif_first_frame, image_format

FIXTURES = Path(__file__).parent / "fixtures" / "arcgis_story"
ITEM = "c2" * 16


def _scenes() -> dict:
    return json.loads((FIXTURES / "storymap_scenes.json").read_text())


def _converted(data: dict) -> convert.Conversion:
    return convert.convert_storymap(data, ITEM)


def test_headings_and_map_nodes_shape_the_chapters():
    result = _converted(_scenes())

    titles = [c.title for c in result.chapters]
    assert titles == ["Open Space", "Waterbodies", None]
    first, second, third = result.chapters
    assert first.scene is None
    assert [b.kind for b in first.blocks] == ["markdown", "image"]
    # The cover's summary is the story's, so the chapter doesn't repeat it.
    assert first.blocks[0].text == "Read the **report** or this."
    assert result.summary == "How parcels protect water."
    image = first.blocks[1]
    assert (image.resource, image.alt, image.caption) == (
        "photo.jpg",
        "A lake at dawn",
        "Round Valley",
    )
    assert second.scene.item_id == "b1" * 16
    assert second.scene.layers == {"parcels-op": False, "gone-op": True}
    assert [b.kind for b in second.blocks] == ["map", "markdown"]
    assert third.scene.item_id == "b3" * 16
    assert third.blocks[-1].text == (
        "[Experience](https://experience.arcgis.com/experience/abc/)"
    )


def test_a_rerun_builds_the_same_chapter_and_block_ids():
    once, twice = _converted(_scenes()), _converted(_scenes())

    assert [c.id for c in once.chapters] == [c.id for c in twice.chapters]
    assert [b.id for c in once.chapters for b in c.blocks] == [
        b.id for c in twice.chapters for b in c.blocks
    ]
    assert (
        _converted(_scenes()).chapters[0].id
        != convert.convert_storymap(_scenes(), "c3" * 16).chapters[0].id
    )


def test_nodes_with_no_equivalent_are_named_by_type():
    losses = _converted(_scenes()).losses

    assert {(item["type"], item["kind"]) for item in losses} == {
        ("timeline", "unsupported"),
        ("embed", "embed"),
    }
    assert next(i for i in losses if i["type"] == "timeline")["node"] == "n-timeline"


def test_an_extent_and_a_viewpoint_become_cameras():
    _, second, third = _converted(_scenes()).chapters

    extent = second.scene.camera
    assert extent["center"] == pytest.approx([-74.111011, 40.57599], abs=1e-6)
    assert 8 < extent["zoom"] < 10
    assert extent["bearing"] == 0.0
    point = third.scene.camera
    assert point["center"] == pytest.approx([-74.5, 40.2], abs=1e-6)
    assert point["zoom"] == 12.0
    # ArcGIS rotation turns the map the other way from a MapLibre bearing.
    assert point["bearing"] == -30.0


def test_a_map_node_without_a_view_takes_its_resources():
    data = _scenes()
    del data["nodes"]["n-map2"]["data"]["viewpoint"]
    data["resources"]["r-map2"]["data"]["initialState"] = {
        "viewpoint": {
            "targetGeometry": {
                "xmin": -75,
                "ymin": 40,
                "xmax": -74,
                "ymax": 41,
                "spatialReference": {"wkid": 4326},
            }
        },
        "mapLayers": [{"id": "zones", "visible": False}],
    }

    third = _converted(data).chapters[2]

    assert third.scene.camera["center"][0] == pytest.approx(-74.5)
    assert third.scene.layers == {"zones": False}


def test_titles_and_captions_placed_in_a_link_stay_literal():
    data = _covered(
        {"title": "Open Space"},
        (
            "n-embed",
            {"type": "embed", "data": {"url": "https://x.org/e", "title": "A*B [C]"}},
        ),
        (
            "n-img",
            {"type": "image", "data": {"image": "r-out", "caption": "Cap _c_"}},
        ),
    )
    data["resources"] = {"r-out": {"data": {"src": "https://x.org/i.png"}}}

    [block] = _converted(data).chapters[-1].blocks

    assert block.text == (
        "[A\\*B \\[C\\]](https://x.org/e)\n\n[Cap \\_c\\_](https://x.org/i.png)"
    )


def test_text_past_a_block_limit_splits_and_a_huge_paragraph_is_cut():
    paragraph = "word " * 3000
    data = {
        "root": "r",
        "nodes": {
            "r": {"type": "story", "children": ["a", "b", "c"]},
            "a": {"type": "text", "data": {"type": "paragraph", "text": paragraph}},
            "b": {"type": "text", "data": {"type": "paragraph", "text": paragraph}},
            "c": {"type": "text", "data": {"type": "paragraph", "text": "x" * 30_000}},
        },
    }

    result = _converted(data)

    blocks = result.chapters[0].blocks
    assert all(len(b.text) <= convert.MAX_TEXT for b in blocks)
    assert len(blocks) == 3
    assert [i["kind"] for i in result.losses] == ["text_cut"]


def test_chapters_and_blocks_past_the_api_caps_are_cut_and_reported():
    children = [f"h{n}" for n in range(convert.MAX_CHAPTERS + 5)]
    nodes = {
        "r": {"type": "story", "children": ["many", *children]},
        "many": {"type": "storycover", "children": [f"s{n}" for n in range(105)]},
        **{f"s{n}": {"type": "separator"} for n in range(105)},
        **{
            f"h{n}": {"type": "text", "data": {"type": "h2", "text": f"Part {n}"}}
            for n in range(convert.MAX_CHAPTERS + 5)
        },
    }

    result = _converted({"root": "r", "nodes": nodes})

    assert len(result.chapters) == convert.MAX_CHAPTERS
    assert len(result.chapters[0].blocks) == convert.MAX_BLOCKS
    assert sorted(i["kind"] for i in result.losses) == ["block_cap", "chapter_cap"]


def test_an_image_without_alt_text_or_caption_is_decorative_and_reported():
    data = {
        "root": "r",
        "nodes": {
            "r": {"type": "story", "children": ["i"]},
            "i": {"type": "image", "data": {"image": "res"}},
        },
        "resources": {"res": {"type": "image", "data": {"resourceId": "a.png"}}},
    }

    result = _converted(data)

    assert result.chapters[0].blocks[0].alt is None
    assert [i["kind"] for i in result.losses] == ["image_alt"]


def test_layouts_are_reported_and_their_content_kept():
    data = json.loads((FIXTURES / "storymap_data.json").read_text())

    result = _converted(data)

    assert ("immersive", "layout") in {(i["type"], i["kind"]) for i in result.losses}
    texts = [b.text for c in result.chapters for b in c.blocks]
    assert any("Inside a slide." in t for t in texts)


def _pixels(png: bytes) -> tuple[int, int, bytes]:
    width, height = struct.unpack(">II", png[16:24])
    pos, idat = 8, b""
    while pos < len(png):
        (size,) = struct.unpack(">I", png[pos : pos + 4])
        kind = png[pos + 4 : pos + 8]
        if kind == b"IDAT":
            idat += png[pos + 8 : pos + 8 + size]
        pos += 12 + size
    raw = zlib.decompress(idat)
    rows = [raw[y * (width + 1) + 1 : (y + 1) * (width + 1)] for y in range(height)]
    return width, height, b"".join(rows)


def test_a_gif_becomes_a_png_of_its_first_frame():
    # An interlaced two-frame GIF, 5 x 9, whose first frame's color indexes
    # are (x * 3 + y * 7) % 6 and whose second frame is all index 5.
    png = gif_first_frame((FIXTURES / "interlaced.gif").read_bytes())

    assert image_format(png) == "png"
    width, height, pixels = _pixels(png)
    assert (width, height) == (5, 9)
    assert list(pixels) == [(x * 3 + y * 7) % 6 for y in range(9) for x in range(5)]
    assert b"tRNS" in png


@pytest.mark.parametrize(
    "data",
    [b"GIF89a", b"GIF89a\x05\x00\x05\x00\x00\x00\x00;", b"not a gif"],
)
def test_a_broken_gif_is_refused(data):
    with pytest.raises(ValueError):
        gif_first_frame(data)


def test_a_gif_over_the_pixel_cap_is_refused_before_decoding():
    header = b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0, 0, 0)
    frame = b"," + struct.pack("<HHHHB", 0, 0, 4000, 4000, 0)

    with pytest.raises(ValueError, match="too large"):
        gif_first_frame(header + frame + b"\x02\x00;")


def test_a_gif_of_clear_codes_alone_is_refused():
    bits = nbits = 0
    stream = bytearray()
    for _ in range(10_000):
        bits |= 4 << nbits  # the clear code at the 2-bit minimum code size
        nbits += 3
        while nbits >= 8:
            stream.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8
    blocks = b"".join(
        bytes([len(chunk)]) + chunk
        for chunk in (stream[i : i + 255] for i in range(0, len(stream), 255))
    )
    header = b"GIF89a" + struct.pack("<HHBBB", 2, 2, 0x81, 0, 0) + bytes(12)
    frame = b"," + struct.pack("<HHHHB", 0, 0, 2, 2, 0)

    with pytest.raises(ValueError, match="bad LZW data"):
        gif_first_frame(header + frame + b"\x02" + blocks + b"\x00;")


def _chain(length: int, *, loop: bool = False) -> dict:
    nodes = {
        f"n{i}": {"type": "sidecar", "children": [f"n{i + 1}"]} for i in range(length)
    }
    nodes[f"n{length}"] = {
        "type": "text",
        "data": {"type": "paragraph", "text": "Deep text."},
        "children": ["n0"] if loop else [],
    }
    nodes["root"] = {"type": "story", "children": ["n0"]}
    return {"root": "root", "nodes": nodes}


def test_a_node_cycle_is_walked_once():
    result = _converted(_chain(1, loop=True))

    texts = [b.text for c in result.chapters for b in c.blocks]
    assert texts == ["Deep text."]


def test_nodes_nested_past_the_depth_limit_are_reported():
    result = _converted(_chain(40))

    assert not [b for c in result.chapters for b in c.blocks]
    assert [i["kind"] for i in result.losses if i["kind"] == "too_deep"] == ["too_deep"]


def _covered(cover: dict, *after: tuple[str, dict]) -> dict:
    nodes = {"n-cover": {"type": "storycover", "data": cover}}
    nodes.update(dict(after))
    nodes["root"] = {"type": "story", "children": list(nodes)}
    return {"root": "root", "nodes": nodes}


_HEADING = ("n-h2", {"type": "text", "data": {"type": "h2", "text": "Next"}})
_PARAGRAPH = ("n-p", {"type": "text", "data": {"type": "paragraph", "text": "Body."}})


def test_a_cover_with_only_its_title_and_summary_adds_no_chapter():
    cover = {"title": "Open Space", "summary": "About it.", "byline": ""}

    data = _covered(cover, _HEADING, _PARAGRAPH)

    result = convert.convert_storymap(data, ITEM, "Open Space")

    assert [c.title for c in result.chapters] == ["Next"]
    assert result.summary == "About it."
    # A story titled otherwise keeps the cover's title as a chapter.
    renamed = convert.convert_storymap(data, ITEM, "Parks plan")
    assert [c.title for c in renamed.chapters] == ["Open Space", "Next"]


def test_a_cover_summary_past_the_story_limit_is_cut_and_reported():
    cover = {"title": "Open Space", "summary": "x" * 2100}

    result = _converted(_covered(cover, _HEADING, _PARAGRAPH))

    assert len(result.summary) == 2000
    assert [i["kind"] for i in result.losses] == ["text_cut"]


def test_a_cover_with_a_byline_keeps_its_chapter_without_the_summary():
    cover = {
        "title": "Open Space",
        "summary": "About it.",
        "byline": "By <b>Bio: </b>Ann",
    }

    result = _converted(_covered(cover, _HEADING, _PARAGRAPH))

    first = result.chapters[0]
    assert first.title == "Open Space"
    assert [b.text for b in first.blocks] == ["By **Bio:** Ann"]


def test_a_story_of_only_a_cover_keeps_one_chapter():
    result = _converted(_covered({"title": "Open Space", "summary": "About it."}))

    assert [c.title for c in result.chapters] == ["Open Space"]


def test_children_that_are_not_a_list_are_skipped():
    data = {"root": "r", "nodes": {"r": {"type": "story", "children": 5}}}

    assert _converted(data).chapters is not None


def test_an_external_image_url_is_encoded_like_a_link():
    data = {
        "root": "r",
        "nodes": {
            "r": {"type": "story", "children": ["i"]},
            "i": {"type": "image", "data": {"image": "res", "caption": "C"}},
        },
        "resources": {"res": {"data": {"src": "https://x.org/a b(1).png"}}},
    }

    [block] = _converted(data).chapters[-1].blocks

    assert block.text == "[C](https://x.org/a%20b%281%29.png)"


def test_a_gif_frame_with_fewer_pixels_than_it_declares_is_refused():
    header = b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + bytes(6)
    frame = b"," + struct.pack("<HHHHB", 0, 0, 1, 1, 0)
    # A clear code, then the end code: no pixel.
    data = b"\x02\x01\x2c\x00;"

    with pytest.raises(ValueError, match="fewer pixels"):
        gif_first_frame(header + frame + data)


def test_a_projected_point_off_the_map_falls_back_to_the_resource_view():
    data = _scenes()
    data["nodes"]["n-map2"]["data"]["viewpoint"]["targetGeometry"] = {
        "x": 0,
        "y": 1e10,
        "spatialReference": {"wkid": 3857},
    }
    data["resources"]["r-map2"]["data"]["extent"] = {
        "xmin": -75,
        "ymin": 40,
        "xmax": -74,
        "ymax": 41,
        "spatialReference": {"wkid": 4326},
    }

    third = _converted(data).chapters[2]

    assert third.scene.camera["center"][0] == pytest.approx(-74.5)


@pytest.mark.parametrize("text", ["", "Plain words."])
def test_a_text_node_whose_subtype_is_not_a_string_reads_as_plain_text(text):
    data = _scenes()
    data["nodes"]["n-after"]["data"] = {"type": [], "text": text}

    second = _converted(data).chapters[1]

    shown = [b.text for b in second.blocks if b.kind == "markdown"]
    assert shown == ([text] if text else [])


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://experience.arcgis.com/experience/abc/", True),
        (None, False),
        ("ftp://files.test/a", False),
    ],
)
def test_an_embed_loss_says_whether_a_link_was_kept(url, kept):
    data = _scenes()
    data["nodes"]["n-embed"]["data"] = {"title": "Experience", "url": url}

    result = _converted(data)

    [lost] = [i for i in result.losses if i["type"] == "embed"]
    assert lost["detail"].endswith("a link was kept" if kept else "left out")
    links = [
        b.text for c in result.chapters for b in c.blocks if "Experience" in b.text
    ]
    assert bool(links) is kept
