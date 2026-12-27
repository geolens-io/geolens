"""What the catalog objects carry: addresses, selection, the report, a second trip."""

from __future__ import annotations

import json
import logging
import uuid

import pytest
from sqlalchemy import delete, select, text, update

from app.core.persistent_config import BASEMAPS
from app.modules.audit.models import AuditLog
from app.modules.catalog.authorization import REDACTED_SUMMARY
from app.modules.catalog.collections.models import Collection, CollectionDataset
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    Record,
    RecordDistribution,
)
from app.modules.catalog.maps.icon_slots import visit_icons
from app.modules.catalog.maps.models import Map, MapIconAsset, MapLayer
from app.modules.catalog.stories.models import Story
from app.modules.workspace import export_jobs, package as pkg
from app.modules.workspace.checks import check_package
from app.modules.workspace.export_catalog import (
    Objects,
    Report,
    _Addresses,
    author_address,
    service_address,
)
from app.modules.workspace.export_request import (
    Scope,
    estimate,
    read_catalog,
    resolve_scope,
)
from app.modules.workspace.models import WorkspaceImport, WorkspaceImportItem
from app.platform.extensions import WorkspaceTransferRefusal, _extensions
from app.platform.jobs.models import (
    ARCHIVE_PENDING_METADATA_KEY,
    PUBLISH_FOLLOWUPS_FIELD,
    IngestJob,
)
from app.platform.storage.provider import get_storage
from app.processing.raster.models import DatasetAsset
from tests.factories import create_dataset, create_raster_dataset
from tests.test_quota_bulk_usage import _count_queries
from tests.test_workspace_export_job import (
    check,
    every_byte,
    made_here,
    queue,
    read_package,
    run,
    state,
    table_name,
    vector_dataset,
)

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export")]

SECRET = "zzSECRETzz"


@pytest.fixture
async def world(test_db_session, monkeypatch):
    async with made_here(test_db_session, monkeypatch) as made:
        yield made


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        (
            f"https://user:{SECRET}@maps.example/wms?service=WMS&REQUEST=GetMap&layers=a#{SECRET}",
            "https://maps.example/wms?service=WMS&REQUEST=GetMap&layers=a",
        ),
        (
            f"https://maps.example/rest/0?f=json&token={SECRET}",
            "https://maps.example/rest/0",
        ),
        (f"https://maps.example/x?where=1%3D1&sig={SECRET}", "https://maps.example/x"),
        # A name nobody lists as a secret still isn't on the data list.
        (f"https://maps.example/x?f=json&ticket={SECRET}", "https://maps.example/x"),
        (f"https://maps.example/x?f=json&{SECRET}", "https://maps.example/x"),
        (
            "https://maps.example/wfs?service=WFS&typename=a",
            "https://maps.example/wfs?service=WFS&typename=a",
        ),
    ],
)
def test_a_service_address_keeps_only_data_parameters(url, kept):
    assert service_address(url) == kept


def test_an_authors_address_changes_only_when_it_holds_a_credential():
    assert author_address("https://example.org/page?id=3#top") == (
        "https://example.org/page?id=3#top"
    )
    assert SECRET not in author_address(f"https://u:{SECRET}@example.org/page")
    assert SECRET not in author_address(f"https://example.org/?api_key={SECRET}")


@pytest.mark.parametrize(
    "written",
    [
        "See https://example.org/page for more.\n\nThe second paragraph.",
        "See https://example.org/page for more.\r\n\r\nThe second paragraph.",
        "First.\n\n  See\thttps://example.org/page?id=3&layer=a#top.\nLast. ",
        "[Map](https://example.org/a_(b)?id=1#x)\n- [List](http://localhost:8080/)\n",
        "Web: https://example.org\ninfo@example.org\nTel. 030 1234",
        "https://gis.city.example:6443\nContact: gis@city.example",
        "Server https://gis.city.example:6443 is run by Ana (ana@city.example)",
        "https://city.example:8443/@team",
        "https://city.example:8443/feedback?to=gis@city.example",
        "http://localhost:3000/@fs/x.js",
        "https://city.example\nHours: 9:00-17:00 @ City Hall",
        "https://example.org and https://b.example\n\nWrite to me@example.org",
        "https://example.org/x?id=3 explains login & password.\nMore.",
        '<a href="https://example.org/?id=3">Map</a>\n<p>me@example.org</p>',
    ],
    ids=lambda _: "case",
)
def test_a_text_with_plain_links_stays_as_written(written):
    assert author_address(written) == written


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (
            "Read https://a.example/x?token={s} today.\n\nThe second paragraph.",
            "Read https://a.example/x today.\n\nThe second paragraph.",
        ),
        (
            "See https://a.example/x?token={s} GeoLens portal",
            "See https://a.example/x GeoLens portal",
        ),
        (
            "See https://a.example/x?token={s} OpenStreetMap data",
            "See https://a.example/x OpenStreetMap data",
        ),
        (
            "See https://a.example/x?token={s} ArcGIS portal",
            "See https://a.example/x ArcGIS portal",
        ),
        (
            '[Map](https://a.example/x?token={s} "GeoLens map")',
            '[Map](https://a.example/x "GeoLens map")',
        ),
        (
            "Use `https://a.example/x?token={s}` here.",
            "Use `https://a.example/x` here.",
        ),
        (
            "Template https://a.example/{{{{path}}}}?token={{{{token}}}}.",
            "Template https://a.example/{{path}}.",
        ),
        (
            "See https://ana.lee:123/rest@host for details.",
            "See <unparsable URL> for details.",
        ),
        (
            "https://city.example:8443/@team?token={s}",
            "<unparsable URL>",
        ),
        (
            "Maps: https://a.example/x?id=3&sig={s}.\nSecond line, 2024.",
            "Maps: https://a.example/x.\nSecond line, 2024.",
        ),
        (
            "https://a.example/?id=1#b, https://u:{s}@b.example/y and "
            "https://c.example/?key={s}; https://d.example/?id=2",
            "https://a.example/?id=1#b, https://b.example/y and "
            "https://c.example/; https://d.example/?id=2",
        ),
        (
            "The file s3://key:{s}@bucket/d.tif holds it.",
            "The file s3://bucket/d.tif holds it.",
        ),
        (
            "Open [the map](https://a.example/x?token={s}) and "
            "[the list](https://a.example/y?id=3).",
            "Open [the map](https://a.example/x) and "
            "[the list](https://a.example/y?id=3).",
        ),
        (
            '<a href="https://a.example/x?token={s}">Map</a> <b>new</b>',
            '<a href="https://a.example/x">Map</a> <b>new</b>',
        ),
        (
            "An app:/open?token={s} link, a https://[::1/?key={s} one.",
            "An <unparsable URL> link, a <unparsable URL> one.",
        ),
        (
            "By https://a.example/go?u=https%3A%2F%2Fb.example%2F%3Ftoken%3D{s} only.",
            "By https://a.example/go only.",
        ),
    ],
    ids=lambda _: "case",
)
def test_only_the_link_with_a_credential_is_cut(written, kept):
    assert author_address(written.format(s=SECRET)) == kept


@pytest.mark.parametrize("gap", ["\n", "\r\n", " "])
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (
            "A https://a.example/x?token=zzSEC{gap}RETzz9 in a text.",
            "A https://a.example/x in a text.",
        ),
        (
            "A https://a.example/x?token=zzSEC{gap}RETzz9,https://c.example/z?id=3.",
            "A https://a.example/x,https://c.example/z?id=3.",
        ),
        (
            "A https://a.example/x?token=zzSEC{gap}RETzz9;https://c.example/z?sig=zzSECRETzz.",
            "A https://a.example/x;https://c.example/z.",
        ),
        (
            "A https://u:zzSEC{gap}RETzz@a.example/x in a text.",
            "A https://a.example/x in a text.",
        ),
        (
            "A https://u:zzSEC{gap}more{gap}RETzz@a.example in a text.",
            "A https://a.example in a text.",
        ),
        (
            "A https://user:123{gap}more{gap}RETzz@a.example in a text.",
            "A https://a.example in a text.",
        ),
        (
            "A https://user:123{gap}_**more@maps.example_** in a text.",
            "A https://maps.example_** in a text.",
        ),
        (
            "A https://u:zz@SEC{gap}RETzz@a.example/x in a text.",
            "A https://a.example/x in a text.",
        ),
        (
            "A https://a.example/x?id=a{gap}b&token=zzSECRETzz in a text.",
            "A https://a.example/x in a text.",
        ),
        (
            "A https://a.example/x?token={gap}zzSECRETzz in a text.",
            "A https://a.example/x in a text.",
        ),
    ],
    ids=lambda _: "case",
)
def test_a_credential_split_by_a_space_or_line_break_goes_whole(written, kept, gap):
    assert author_address(written.format(gap=gap)) == kept


@pytest.mark.parametrize(
    "written",
    [
        "A https://a.example/x?tok\nen=zzSECRETzz in a text.",
        "A https:\n//u:zzSECRETzz@a.example/x in a text.",
        "A https://a.example/x?id=3\n&token=zzSECRETzz in a text.",
        "A https://a.example/x?api_k ey=zzSECRETzz in a text.",
        "A https ://a.example/x?key=zzSECRETzz in a text.",
        "A https://a.example/x?u=https://u:zzSEC RETzz@b.example/ in a text.",
        "A https://a.example/x?token=zzSECRETzz\nzzRet in a text.",
        "A https://a.example/x?token=zzSEC\n RetXYZ in a text.",
        "A https://a.example/x?token=zzSEC\nretzz in a text.",
        "A https://a.example/x?token=zzSEC\nret\nzz in a text.",
        "A https://a.example/x?token=zzSEC\n_ret_zz in a text.",
        "A https://a.example/x?token=zzSEC\r\n  retzz in a text.",
        "A https://a.example/x?token=zzSEC\tretzz in a text.",
        "A https://a.example/x?token=zzSEC\u2028retzz in a text.",
    ],
    ids=lambda _: "case",
)
def test_a_break_anywhere_in_a_link_hides_no_credential(written):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    assert addresses.authored_in({"text": written}, "/draft") == {
        "text": "A https://a.example/x in a text."
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("word", "redacted"),
    [
        ("a" * 8000, False),
        ("abcdefgh١" * 800, False),
        ("aB12345", False),
        ("abcd-ABCD1234", False),
        ("abcdABCD1", True),
        ("abcdefgh١X", True),
        ("计划-abcDef12", True),
    ],
    ids=lambda _: "case",
)
def test_only_key_fragments_are_removed_after_intervening_words(word, redacted):
    written = f"See https://a.example/x?token={SECRET} and {word} for details."
    kept = "" if redacted else f" and {word}"
    assert author_address(written) == f"See https://a.example/x{kept} for details."


@pytest.mark.parametrize(
    "written",
    [
        '<a href="https://maps.example/a?id=1\n&amp;layer=2&#38;view=map">A &amp; B</a>',
        r"[Example](https://maps.example/a?id=1\&amp;sig=example)",
        "Show https://maps.example/a?id=1&amp;sig=example as written.",
        "https://a.example/?sources=https://b.example/z,https://c.example/z&layer=3",
        "Tiles: https://gis.example:8080/{z}/{x}/{y}@2x.png",
        "https://[2001:db8::1]/@team",
        "https://[2001:db8::1]:8443/@team",
        "https://GIS.EXAMPLE:8080\nContact: user@city.example",
        "https://maps.example:8443\nKontakt: karten@stadt.example",
        "https://maps.example:8443\nKontakt karten+team@stadt.example",
        "https://maps.example:8443 or contact maps1@example.org.",
        "See https://maps.example:8443 or write to maps2@city.example.",
        "See https://maps.example:8443 or write to maps+data@city.example.",
        "https://maps.example:8443\r\nCorreo:mapas@ciudad.example",
        "https://maps.example:8443\n(maps@example.org)",
        "https://maps.example:8443.\ninfo@example.org",
        "https://maps.example:8443\n\ninfo@example.org",
        "https://maps.example:8443 is maintained by maps@example.org",
        "See https://GIS.Example:8443/wms?service=WMS&layers=a,b for coverage.",
        "https://GIS.Example:8443/WMS?contact=maps@city.example",
        "https://atlas:8080?label=local@map.test",
        "https://atlas:8080/map?label=x@y",
        "[Map](https://atlas:8080/map?layer=roads&label=local@map.test)",
        "See https://intranet or contact maps@example.org.",
        "See https://intranet or contact maps+team@example.org.",
        "See https://intranet. Contact maps@example.org.",
        "See https://intranet:8443 or contact maps@example.org.",
        "Visit https://intranet:8443. See [Map](https://data.example/a)@team.",
        'Visit https://intranet:8443/roads. See the survey by [City GIS](https://data.example/staff "Survey team")@team.',
        "Visit (https://intranet:8443/roads). See [Map](https://data.example/a)@maps.example",
        "See https://[2001:db8::1] or contact maps@example.org.",
        "See https://[2001:db8::1]:8443. Contact maps@example.org.",
        "See (https://maps.example/map) or contact maps@example.org.",
        "See (https://intranet)\n@team",
        "See (https://maps.example),maps@example.org.",
        "See (https://maps.example:8443),maps@example.org.",
        "(See (https://maps.example:8443),maps@example.org.)",
        "See (https://maps.example:8443);maps@example.org.",
        "See (https://intranet:8443);@maps.",
        "See (https://[2001:db8::1]:8443),maps@example.org.",
        "[Map](https://maps.example)[maps@example.org](mailto:maps@example.org)",
        "Visit https://maps.example [Map](https://data.example/a)@maps.example",
        'Visit https://maps.example:8443<br>[Map](<https://data.example/a> "Map")@team.',
        "Visit https://maps.example:8443 [Map](https://data.example/a)@maps.example",
        'Visit https://maps.example:8443/roads [Map](https://data.example/a "Roads")@maps.example',
        'Visit https://[::1]:8443 [Map](https://data.example/a "Roads")@maps.example',
        "Visit https://maps.example:8443[Map](https://data.example/a)@maps.example",
        "Visit https://maps.example or [Contact](mailto:team@example.org)",
        "Visit https://maps.example or [Contact](mailto:team@example.org) @team",
        "Visit https://maps.example or [Contact](mailto:team@example.org)\n@team",
        "Visit https://maps.example or [Map](local)[@team](mailto:team@example.org)",
        "Visit https://maps.example or [@team](https://team.example.org)",
        "Visit https://maps.example or **[Contact](mailto:team@example.org)**",
        "Visit https://maps.example or _[Contact](mailto:team@example.org)_",
        "Visit https://maps.example or **[Contact](mailto:team@example.org) for help**",
        "Visit https://maps.example or _[Contact](mailto:team@example.org)._",
        "Visit https://maps.example or **[@team](https://team.example.org)**",
        "Visit https://maps.example or _[@team](https://team.example.org)_",
    ],
)
def test_export_keeps_authored_map_links(written):
    addresses = _Addresses(report := Report(), "map", None, "Texts")
    assert addresses.authored_in([written], "/bookmarks") == [written]
    assert report.entries == []


@pytest.mark.parametrize(
    "gap",
    [" ", "<br>", ". See the survey by ", "\n\nSee the latest roads map below.\n\n"],
)
@pytest.mark.parametrize(
    "portal",
    [
        "https://intranet:8443/roads",
        "https://intranet:8443?layer=roads",
        "https://intranet:8443#roads",
        "[Roads](https://intranet:8443/roads)",
        '[Roads](https://intranet:8443/roads "Roads")',
    ],
)
@pytest.mark.parametrize("credit_title", ["", ' "Survey team"'])
def test_export_keeps_a_closed_story_link_before_a_map_credit(
    gap, portal, credit_title
):
    text = (
        f"Visit {portal}{gap}[City GIS](https://data.example/staff{credit_title})@team."
    )
    draft = {"chapters": [{"blocks": [{"config": {"text": text}}]}]}
    addresses = _Addresses(report := Report(), "story", None, "Story")
    assert addresses.authored_in(draft, "/draft") == draft
    assert report.entries == []


@pytest.mark.parametrize("tail", ["/roads", "?layer=roads", "#roads"])
@pytest.mark.parametrize("divider", ["|", " | ", "| ", " |"])
@pytest.mark.parametrize("mark", ["", "**"])
def test_export_keeps_a_story_table_credit_in_its_own_cell(tail, divider, mark):
    text = (
        "|Map|Credit|Count|\n|---|---|---|\n"
        f"|https://intranet:8443{tail}{divider}"
        f"{mark}[City GIS](https://data.example/staff)@team{mark}|20 samples|"
    )
    draft = {"chapters": [{"blocks": [{"config": {"text": text}}]}]}
    addresses = _Addresses(report := Report(), "story", None, "Story")
    assert addresses.authored_in(draft, "/draft") == draft
    assert report.entries == []


@pytest.mark.parametrize("part", ["SAM/PLE", "SAM?PLE", "SAM#PLE", "12345", "SAMPLE"])
@pytest.mark.parametrize("title", ["", ' "Roads map"', " 'Roads map'", " (Roads map)"])
@pytest.mark.parametrize("gap", ["", " ", "<br>"])
@pytest.mark.parametrize(
    "target", ["https://data.example/a", "<https://data.example/a>"]
)
def test_export_cuts_user_info_across_a_map_link(part, title, gap, target):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    text = f"See https://person:{part}{gap}[Map]({target}{title})@maps.example"
    after = " and [Data](https://data.example/b)."
    query = "?sig=SECOND" if title else ""
    draft = {"text": text + query + after}
    assert addresses.authored_in(draft, "/draft") == {
        "text": "See <unparsable URL>" + after
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize("gap", [" ", "\n", "\r\n", "\t", "\u2028", "\n\n", "\u2029"])
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("https://person:{gap}SAMPLE [x](y)@maps.example", "<unparsable URL>"),
        (
            'https://person:SAM/PLE{gap}[Map](<https://data.example/a> "Roads")@maps.example/b',
            "<unparsable URL>",
        ),
        (
            "https://person:SAMPLE{gap}[Map](https://data.example/a)@maps.example",
            "<unparsable URL>",
        ),
        (
            "https://person:{gap}SAMPLE [Map](https://data.example/a)@maps.example",
            "<unparsable URL>",
        ),
        (
            "https://person:{gap}SAMPLE[Map](https://data.example/a)@maps.example",
            "<unparsable URL>",
        ),
        (
            "https://person:12345/roads[Map](https://data.example/a)@maps.example{gap}[Data](https://data.example)",
            "<unparsable URL>{gap}[Data](https://data.example)",
        ),
        (
            "https://person:SAMPLE[Map](https://data.example/a)@maps.example{gap}[Data](https://data.example)",
            "<unparsable URL>{gap}[Data](https://data.example)",
        ),
        ("https://person:{gap}SAMPLE **[x](y)**@maps.example", "<unparsable URL>"),
        ("https://person:{gap}SAMPLE ![x](y(z))more@maps.example", "<unparsable URL>"),
        (
            "[Map](https://person:{gap}SAMPLE [x](y)@maps.example?id=1{gap}&sig=SECOND)",
            "[Map](<unparsable URL>)",
        ),
        ("https://u:FIRST@maps.example/a?id=1{gap}&sig=SECOND", "{base}"),
        (
            "https://u:FIRST@maps.example/a?id=1{gap}[Data](https://data.example?sig=SECOND)",
            "{base}{gap}[Data](https://data.example)",
        ),
        ("{base}?token=FIRST&id=1{gap}&si{gap}g={gap}SECOND", "{base}"),
        ("{base}?id=1&{gap}%73ig=SECOND", "{base}"),
        (
            '<a href="https://u:FIRST@maps.example/a?id=1{gap}&view=2{gap}&sig=SECOND">Map</a>',
            '<a href="{base}">Map</a>',
        ),
    ],
    ids=lambda _: "case",
)
def test_export_cuts_credentials_across_markup_and_paragraphs(written, kept, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    values = {"base": "https://maps.example/a", "gap": gap}
    text = f"See {written.format(**values)} for details."
    assert addresses.authored_in({"text": text}, "/draft") == {
        "text": f"See {kept.format(**values)} for details."
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    "gap", [" ", "\t", "\n", "\r\n", "\x85", "\u2028", "\u2029", "\n\n"]
)
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (
            '<a href="https://user:{gap}SAMPLE [x](y)@maps.example">Map</a>',
            '<a href="<unparsable URL>">Map</a>',
        ),
        (
            "[Map](https://user:{gap}SAMPLE [x](y)@maps.example)[Contact](mailto:team@example.org)",
            "[Map](<unparsable URL>)[Contact](mailto:team@example.org)",
        ),
        (
            "[Map](https://user:{gap}SAMPLE [x](y)@maps.example)[Data](https://data.example?sig=SECOND)",
            "[Map](<unparsable URL>)[Data](https://data.example)",
        ),
        (
            '[Map](https://user:{gap}SAMPLE [x](y)@maps.example{gap}?sig=SECOND "Title")',
            '[Map](<unparsable URL> "Title")',
        ),
        (
            '<a href="https://u:FIRST@maps.example/Map Service{gap}?sig=SECOND">Visit</a>',
            '<a href="https://maps.example/Map Service{space}">Visit</a>',
        ),
        (
            "[Map](https://u:FIRST@maps.example/City Map Service{gap}?id=1{gap}&sig=SECOND)",
            "[Map](https://maps.example/City Map Service{space})",
        ),
        (
            "https://u:FIRST@maps.example/Map Service{gap}?sig=SECOND",
            "https://maps.example/Map Service{space}",
        ),
        (
            "https://person:\nSAMPLE [x](y)@maps.example/Map Service{gap}?sig=SECOND",
            "<unparsable URL>",
        ),
        ("https://u:zz@SAMPLE{gap}more@maps.example", "https://maps.example"),
        ("https://person:{gap}SAMPLE **[x](y)**more@maps.example", "<unparsable URL>"),
        (
            "https://person:\nSAMPLE **[x](y)**{gap}more@maps.example",
            "<unparsable URL>",
        ),
        ("https://person:\nSAMPLE [x](y){gap}@maps.example", "<unparsable URL>"),
        ("https://person:\nSAMPLE _[x](y)_more{gap}@maps.example", "<unparsable URL>"),
        (
            "https://person:\nSAMPLE _[x](y)_{gap}more{gap}@maps.example",
            "<unparsable URL>",
        ),
        (
            "https://u:FIRST@maps.example{gap}[Contact](mailto:team@example.org)",
            "https://maps.example{gap}[Contact](mailto:team@example.org)",
        ),
        (
            "https://maps.example.{gap}**[@team](https://team.example?sig=SECOND)**",
            "https://maps.example.{gap}**[@team](https://team.example)**",
        ),
    ],
    ids=lambda _: "case",
)
def test_export_keeps_each_wrapped_link_inside_its_delimiters(written, kept, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    draft = {"text": written.format(gap=gap)}
    assert addresses.authored_in(draft, "/draft") == {
        "text": kept.format(gap=gap, space=" " if gap == " " else "")
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    "host", ["maps.example.", "maps.example:8443", "intranet", "[::1]"]
)
@pytest.mark.parametrize("gap", [" ", "\n", "\n\n", "\u2029"])
def test_export_keeps_a_contact_link_after_a_complete_host(host, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    draft = {"text": f"Visit https://{host}{gap}[Contact](mailto:team@example.org)"}
    assert addresses.authored_in(draft, "/draft") == draft
    assert report.entries == []


@pytest.mark.parametrize("gap", [" ", "\u00a0", "\n", "\r\n", "\t", "\u2028"])
@pytest.mark.parametrize(
    "written",
    [
        "Map: https://maps.example:8443{gap}Contact us at maps@city.example.",
        "See https://maps.example:8443{gap}for map 2 write to maps@city.example.",
        "See https://maps.example:8443{gap}or write to maps2@city.example.",
        "See https://MAPS.example:8443 or write{gap}to Maps+Data@city.example.",
        "See https://maps.example:8443 for details,{gap}write to maps@city.example.",
        "Map: https://maps.example:8443{gap}Questions: write to maps@city.example.",
        "Open https://maps.example:8443{gap}for EPSG:4326 maps by maps@city.example",
        "Open https://maps.example:8443{gap}EPSG:4326 by maps@city.example",
        "Open https://maps.example:8443{gap}1:25,000 by maps@city.example",
        "Open https://maps.example:8443{gap}WGS84 by maps@city.example",
        "Siehe https://maps.example:8443{gap}für Karten im Maßstab 1:25.000 von maps@city.example",
        "Visita https://maps.example:8443{gap}a escala 1:25.000 de maps@city.example.",
        "Voir https://maps.example:8443{gap}au 1 : 25\u202f000 par maps@city.example.",
        "Karte https://maps.example:8443{gap}„E-Mail: maps@city.example“ Stand: {{date}}.",
        "Carte https://maps.example:8443{gap}Courriel : « maps@city.example » ({{date}}).",
        "地图 https://maps.example:8443{gap}1：25，000 制图 maps@city.example。",
        "地图 https://maps.example{gap}联系人 maps@city.example。",
        "地图 https://maps.example:8443{gap}（maps@city.example）",
        "地图 https://maps.example:8443{gap}联系人：maps@city.example！",
        "地图 https://maps.example{gap}地图联系人：maps@city.example。",
        "地图 https://maps.example:8443{gap}邮箱: maps@city.example。",
        "地图 https://maps.example{gap}制图：maps@city.example。",
        "地图 https://maps.example:8443{gap}作者：maps@city.example。",
        "Open https://maps.example:8443 for 1:25000 maps{gap}by maps@city.example",
    ],
)
def test_export_keeps_contact_prose_across_a_wrap(written, gap):
    addresses = _Addresses(report := Report(), "map", None, "Map")
    popup = {"template": written.format(gap=gap)}
    assert addresses.authored_in(popup, "/popup_config") == popup
    assert report.entries == []


@pytest.mark.parametrize("port", ["", ":8443"])
@pytest.mark.parametrize("separator", [":", "：", ": ", " ："])
@pytest.mark.parametrize(
    "label", ["Email", "E-Mail", "Correo", "E-mail", "电子邮箱", "电子邮箱地址"]
)
def test_export_keeps_an_email_credit_in_a_popup_title(port, separator, label):
    addresses = _Addresses(report := Report(), "map", None, "Map")
    popup = {
        "expression": f"地图 https://maps.example{port} {label}{separator}maps@city.example。"
    }
    assert addresses.authored_in(popup, "/popup_config") == popup
    assert report.entries == []


@pytest.mark.parametrize("port", ["", ":8443"])
@pytest.mark.parametrize(
    "credit",
    [
        "Email: maps@city.example—updated {date}",
        "Email:maps@city.example—updated {date}",
        "E-Mail: maps@city.example–Stand {date}",
        "电子邮箱：maps@city.example。每月更新。",
        "电子邮箱：maps@city.example。更新时间：{date}",
        "电子邮箱：maps@city.example！请联系。",
        "电子邮箱：maps@city.example？请联系。",
        "电子邮箱：maps@city.example，更新日期：{date}",
        "联系人：maps@city.example；电话：12345",
        "作者：maps@city.example、每月更新。",
        "（电子邮箱：maps@city.example）更新日期：{date}",
        "电子邮箱：maps@city.example（每月更新）",
        "电子邮箱：（maps@city.example）更新日期：{date}",
    ],
)
def test_export_keeps_prose_after_a_popup_credit_on_each_export(port, credit):
    host = f"https://maps.example{port}"
    _check_popup_credit(f"地图 {host}", f" {credit}")


@pytest.mark.parametrize(
    ("link", "credit"),
    [
        ("Map https://maps.example", ". Email: maps@city.example—updated {date}"),
        ("Map: https://maps.example:8443", " | EPSG:4326 | gis@city.example"),
        ("Map https://maps.example:8443", " EPSG:4326 | gis@city.example"),
        ("Carte https://maps.example:8443", "\n1 : 25 000 | gis@city.example"),
        ("Carte https://maps.example:8443", " — 1:25 000 — gis@city.example"),
        ("Map: https://maps.example:8443", " ArcGIS REST service by gis@city.example"),
        ("地图 https://maps.example:8443", "， 电子邮箱：maps@city.example。"),
    ],
)
def test_export_keeps_the_map_address_before_a_separate_credit(link, credit):
    _check_popup_credit(link, credit)


@pytest.mark.parametrize(
    "credit",
    [
        " | EPSG:4326 | gis@city.example | Parks & Recreation",
        " | EPSG:4326 | 1:25,000 | gis@city.example",
        " | 1 cm = 1 km | gis@city.example",
        " | Scale = 1:25,000 | gis@city.example | #4",
        " | 1cm=1km | gis@city.example",
        " | Parks & Recreation | 1 in = 1 mi | gis@city.example",
        " — Depth = 3 m — 1 cm = 1 km — gis@city.example",
        "\n✉ gis@city.example",
        " (EPSG:4326) — gis@city.example",
        " (EPSG:4326) (1:25,000) — gis@city.example. Questions?",
        " EPSG:4326 1:25,000 | gis@city.example, Parks & Recreation",
        " (EPSG:4326) — (1 : 25 000) — gis@city.example",
        " | EPSG:4326 | | 1:25,000 | gis@city.example | #4",
        " | EPSG:4326 | gis@city.example | Questions?",
        " | EPSG:4326 | gis@city.example | Team contact: jane@city.example",
        " | 城市地图 | gis@city.example。咨询电话：12345",
        ". Email: maps@city.example—updated {date} | Who & when?",
        "\nMap editor: gis@city.example | Team: data@city.example",
        "\nCartographer: gis@city.example, District #4",
        "\nPress & media: gis@city.example",
        "\nKontakt: Geo-Team <gis@city.example>",
        "\nGet help at maps@city.example or data@city.example",
        "\nPowered by ArcGIS Server • gis@city.example",
        " | EPSG:4326 | gis@city.example, maps@city.example",
        " | EPSG:4326 | gis@city.example\n\n## Parks & Recreation",
    ],
)
def test_export_keeps_each_field_in_a_map_credit(credit):
    _check_popup_credit("Map: https://maps.example:8443", credit)


def _check_popup_credit(link, credit):
    popup = {"expression": f"{link}?sig=FIRST{credit}"}
    first = _Addresses(report := Report(), "map", None, "Map").authored_in(
        popup, "/popup_config"
    )
    expected = {"expression": link + credit}
    assert first == expected
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/popup_config/expression", "address_shortened")
    ]
    addresses = _Addresses(report := Report(), "map", None, "Map")
    assert addresses.authored_in(first, "/popup_config") == expected
    assert report.entries == []


@pytest.mark.parametrize(
    "written",
    [
        "| https://maps.example:8443 | EPSG:4326 | 1:25,000 | gis@city.example | #4 |",
        "| https://maps.example:8443 | 1 cm = 1 km | gis@city.example |",
        "Map: https://maps.example:8443 _gis@city.example_",
        "Map: https://maps.example:8443 __gis@city.example__",
        "Map: https://maps.example `gis@city.example`",
        "Map: https://maps.example ~~gis@city.example~~",
        "Map: https://maps.example:8443 [gis@city.example][gis]",
        "Map: https://maps.example:8443 <span>gis@city.example</span>",
        "Map: https://maps.example:8443 <span class='email'>gis@city.example</span>",
        "Map: **https://maps.example:8443** <em>gis@city.example</em>",
        'Map: https://maps.example:8443 <a href="mailto:gis@city.example"><b>Contact</b></a>',
        'Map: https://maps.example:8443 <a href="mailto:gis@city.example">Contact</a>',
        "Map: https://maps.example:8443 <a class='team' href='mailto:gis@city.example'>Contact</a>",
        "地图 https://maps.example | **电子邮箱：maps@city.example**",
        "地图 https://maps.example:8443\nEPSG:4326 | **电子邮箱：maps@city.example**",
        "1. 地图 https://maps.example:8443\n2. _作者：maps@city.example_",
        "地图 https://maps.example **电子邮箱：maps@city.example**",
        "地图 https://maps.example _电子邮箱：maps@city.example_",
        "<p>Map https://maps.example Contact: maps@city.example</p>",
        "<p>Map https://maps.example <strong>Contact: _maps@city.example_</strong></p>",
        "地图 https://maps.example **电子邮箱**：<em>maps@city.example</em>—每月更新。",
    ],
)
def test_export_keeps_a_formatted_email_credit_in_a_story(written):
    host = "maps.example:8443" if ":8443" in written else "maps.example"
    _check_story_credit(host, written)


@pytest.mark.parametrize("gap", [" ", "\n\nSee the latest roads map below.\n\n"])
@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("**", "**"),
        ("_", "_"),
        ("**_", "_**"),
        ("_**", "**_"),
        ("**_**", "**_**"),
        ("“", "”"),
        ("‘", "’"),
    ],
)
def test_export_keeps_a_formatted_story_address_before_a_map_link(
    opening, closing, gap
):
    text = (
        f"Visit {opening}https://maps.example:8443{closing}"
        f"{gap}[Map](https://data.example/a)@maps.example"
    )
    draft = {"chapters": [{"blocks": [{"config": {"text": text}}]}]}
    addresses = _Addresses(report := Report(), "story", None, "Story")
    assert addresses.authored_in(draft, "/draft") == draft
    assert report.entries == []


@pytest.mark.parametrize(
    ("host", "credit"),
    [
        ("maps.example", "_**gis@city.example**_"),
        ("maps.example:8443", "**_**gis@city.example**_**"),
        ("[::1]", "_**_gis@city.example_**_"),
        ("intranet", "_gis@city.example_"),
        ("intranet:8443", "_**gis@city.example**_"),
        ("intranet", "`gis@city.example`"),
    ],
)
def test_export_keeps_paired_marks_around_a_story_credit(host, credit):
    written = f"Map: https://{host} {credit}"
    assert author_address(written) == written
    _check_story_credit(host, written)


def _check_story_credit(host, written):
    signed = written.replace(host, host + "?sig=FIRST")
    draft = {"chapters": [{"blocks": [{"config": {"text": signed}}]}]}
    addresses = _Addresses(report := Report(), "story", None, "Story")
    first = addresses.authored_in(draft, "/draft")
    assert first == {"chapters": [{"blocks": [{"config": {"text": written}}]}]}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/chapters/0/blocks/0/config/text", "address_shortened")
    ]
    addresses = _Addresses(report := Report(), "story", None, "Story")
    assert addresses.authored_in(first, "/draft") == first
    assert report.entries == []


@pytest.mark.parametrize(
    "gap",
    list(" \t\n\r\x85\u00a0\u2028\u2029") + ["\r\n", "\n\n", " \n\t"],
)
@pytest.mark.parametrize(
    "chunks", [("45",), ("45", "67"), ("45", "67", "89"), ("45", "67", "89", "")]
)
def test_export_shortens_numeric_user_info_split_across_gaps(chunks, gap):
    addresses = _Addresses(report := Report(), "map", None, "Map")
    digits = gap.join(chunks)
    popup = {"template": f"https://user.example:123{gap}{digits}@maps.example"}
    assert addresses.authored_in(popup, "/popup_config") == {
        "template": "https://maps.example"
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/popup_config/template", "address_shortened")
    ]


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\t", "\u2028", " "])
@pytest.mark.parametrize(
    "query",
    [
        "token=FIRST&id=3{gap}&sig=SECOND",
        "token=FIRST&si{gap}g=SECOND",
        "token=FIRST&id=1{gap}23&sig=SECOND",
        "token=FIRST&id={gap}3&%73ig=SECOND",
        "token=FIRST&id=3{gap}&si{gap}g=SECOND",
        "token=FIRST&id=3{gap}&sig={gap}second",
        "token=FIRST&id=3{gap}&view=1{gap}&api_key=SECOND",
        "redirect=demo:/ city{gap}?view=1&legend=app:/map&sig=SECOND",
        "token=FIRST&redirect=app:/ view{gap}?sig=SECOND",
        "token=FIRST&redirect=app:/maps/tra ffi{gap}c?id=1&sig=SECOND#view",
        "redirect={gap}https://b.example/data&sig=SECOND",
        "token=FIRST&redirect={gap}https://b.example/data&sig=SECOND",
        "{gap}redirect{gap}={gap}https://b.example/data{gap}&sig=SECOND",
        "redirect=a{gap}pp:/maps/city/plan/transport&laye{gap}r=1&sig=SECOND",
        "redirect=a{gap}pp:/datasets/marine/observations/{gap}station-42&sig=SECOND",
        "redirect=a{gap}pp:/maps/{gap}city/{gap}plan&lay{gap}er=1&si{gap}g=SECOND",
        "redirect=a{gap}p{gap}p://maps/{gap}city/{gap}plan&lay{gap}er=1&sig=SECOND",
        "token=FIRST&redirect=app:/marine/station{gap}-{gap}42&sig=SECOND",
        "token=FIRST&redirect=a{gap}pp:/maps/{gap}city/{gap}plan&layer=1&sig=SECOND",
        "redirect=a{gap}pp:/maps/traffic&legend=a{gap}pp:/maps/legend&sig=SECOND",
        "redirect=a{gap}pp:/maps/traffic&legend=a{gap}pp:/maps/legend"
        "&details=a{gap}pp:/maps/key&lay{gap}er=1&sig=SECOND",
        "redirect=h{gap}ttps://b.example/data&sig=SECOND",
        "token=FIRST&redirect={gap}htt{gap}ps://b.example/data&sig=SECOND",
    ],
    ids=lambda _: "case",
)
def test_export_cuts_the_whole_wrapped_query(query, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    text = f"See https://maps.example/a?{query.format(gap=gap)} for details."
    draft = {"text": text, "title": "Overview", "links": [text]}
    kept = "See https://maps.example/a for details."

    assert addresses.authored_in(draft, "/draft") == {
        "text": kept,
        "title": "Overview",
        "links": [kept],
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened"),
        ("/draft/links/0", "address_shortened"),
    ]


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\t", "\u2028"])
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("https://u:FIRST@maps.example/a?{gap}sig=SECOND", "{base}"),
        (
            "https://user.example:123{gap}Contact:maps@city.example{gap}?token=FIRST",
            "https://city.example",
        ),
        (
            "https://user.example:123{gap}地图联系人:maps@city.example。{gap}?token=FIRST",
            "https://city.example。",
        ),
        (
            "https://user.example:123{gap}电子邮箱:maps@city.example。每月更新。{gap}?token=FIRST",
            "https://city.example。每月更新。",
        ),
        (
            "https://user.example:123{gap}电子邮箱:maps@city.example，每月更新。{gap}?token=FIRST",
            "https://city.example，每月更新。",
        ),
        (
            "https://user.example:123{gap}电子邮箱:maps@city.example—每月更新。{gap}?token=FIRST",
            "https://city.example—每月更新。",
        ),
        (
            "https://user.example:123{gap}45{gap}电子邮箱:maps@city.example",
            "https://city.example",
        ),
        ("https://u:FIRST@maps.example/a{gap}?sig=SECOND", "{base}"),
        ('<a href="{base}?id=1{gap}&token=FIRST">Map</a>', '<a href="{base}">Map</a>'),
        ("<a href='{base}?{gap}sig={gap}SECOND'>Map</a>", "<a href='{base}'>Map</a>"),
        ("<p>{base}?id=1{gap}&sig=SECOND</p>", "<p>{base}</p>"),
        (
            "See {base}?redirect=a{gap}pp:/path&sig=SECOND for details.",
            "See {base} for details.",
        ),
        ("See {base}?redirect=a{gap}pp:/path{gap}&sig=SECOND.", "See {base}."),
        ("See {base}?redirect=a{gap}pp:/path&si{gap}g=SECOND.", "See {base}."),
        ("See {base}?time=2026-12-26T{gap}15:30:00Z&sig=SECOND?", "See {base}?"),
        ("[Map]({base}{gap}?token=FIRST)", "[Map]({base})"),
        (
            "{base}?token=FIRST{gap}https://other.example/R&D",
            "{base}{gap}https://other.example/R&D",
        ),
        ("{base}?token=FIRST{gap}app:/R&D", "{base}{gap}app:/R&D"),
        (
            '[Map]({base}/(one two{gap}"title"){gap}?token=FIRST)',
            '[Map]({base}/(one two"title"))',
        ),
        (
            '[Map]({base}?token=FIRST{gap}"Map title")',
            '[Map]({base}{gap}"Map title")',
        ),
        (
            "[Map]({base}?id=1{gap}&token=FIRST)[List](https://b.example/list)",
            "[Map]({base})[List](https://b.example/list)",
        ),
        (
            '[Map]({base}?redirect={gap}https://b.example/data{gap}&sig=SECOND "Title")',
            '[Map]({base} "Title")',
        ),
        (
            "{base}?id=1{gap}https://b.example/data?sig=SECOND today.",
            "{base}?id=1{gap}https://b.example/data today.",
        ),
        (
            "{base}?token=FIRST={gap}https://b.example/data?sig=SECOND today.",
            "{base}{gap}https://b.example/data today.",
        ),
    ],
    ids=lambda _: "case",
)
def test_wrapped_query_keeps_the_surrounding_text(written, kept, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    values = {"base": "https://maps.example/a", "gap": gap}
    assert addresses.authored_in([written.format(**values)], "/draft/links") == [
        kept.format(**values)
    ]
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/links/0", "address_shortened")
    ]


@pytest.mark.parametrize("gap", [" ", "\n", "\r\n", "\t", "\u2028"])
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (
            "{base}?redirect=a{gap}pp:/maps/traffic&time=2026-12-26T{gap}12:00:00Z&sig=SECOND?",
            "{base}?",
        ),
        (
            "{base}?redirect=a{gap}pp:/maps/traffic&time=2026-12-26T{gap}12{gap}:00:00Z&sig=SECOND?",
            "{base}?",
        ),
        (
            "<a href = '{base}?token=FIRST&redirect=a{gap}pp:/maps?view=1{gap}&layer=1'>Map</a>",
            "<a href = '{base}'>Map</a>",
        ),
        (
            '<a href="{base}?token=FIRST&redirect=a{gap}pp:/maps/city/plan/transport&layer=1">Map</a>',
            '<a href="{base}">Map</a>',
        ),
        (
            "[Map]({base}?token=FIRST&redirect=a{gap}pp:/maps/city/plan/transport&layer=1)",
            "[Map]({base})",
        ),
        (
            '[Map]({base}?token=FIRST&redirect=a{gap}pp:/maps/{gap}city#view "Map title")',
            '[Map]({base} "Map title")',
        ),
    ],
)
def test_export_keeps_wrapped_query_values_in_one_link(written, kept, gap):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    values = {"base": "https://maps.example/a", "gap": gap}
    draft = {"text": written.format(**values)}
    assert addresses.authored_in(draft, "/draft") == {"text": kept.format(**values)}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize("gap", [" ", "\n", "\r\n", "\t", "\u2028"])
@pytest.mark.parametrize(
    ("second", "kept"),
    [
        ("https://other.example/table", "https://other.example/table"),
        ("https:{gap}//other.example/table", "https://other.example/table"),
        ("https:/{gap}/other.example/table", "https://other.example/table"),
        ("app:/view", "<unparsable URL>"),
    ],
)
def test_export_keeps_prose_before_a_separately_wrapped_query(gap, second, kept):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    prefix = "See https://maps.example/a?id=1 for the map.\nFor the data use "
    text = (
        f"{prefix}{second.format(gap=gap)}{gap}?layer=transport&format=geojson&limit=100000"
        f"{gap}&sig=SECOND for access."
    )
    kept_gap = " " if gap == " " and kept.startswith("https://") else ""
    assert addresses.authored_in({"text": text}, "/draft") == {
        "text": f"{prefix}{kept}{kept_gap} for access."
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize("gap", [" ", "\n", "\r\n", "\t", "\u2028"])
@pytest.mark.parametrize(
    "after",
    [
        '\n<a href="https://other.example/">Details</a>',
        "\nlabel=Overview",
        " = Research and Development",
        "\n===",
        "\n= Research and Development",
        "\n\nMap scale = 1:1000",
    ],
)
def test_export_keeps_an_app_link_before_an_unrelated_assignment(gap, after):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    base = "https://maps.example/x"
    rest = f"{gap}app:/R&D{after}"
    draft = {"text": f"{base}?token={SECRET}{rest}"}
    assert addresses.authored_in(draft, "/draft") == {"text": base + rest}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize("value", ["1\n2\n3", "1\n{name}"])
def test_a_wrapped_value_before_a_second_credential_stays_in_the_query(value):
    written = f"See https://maps.example/a?token=FIRST&id={value}&sig=SECOND today."
    assert author_address(written) == "See https://maps.example/a today."


@pytest.mark.parametrize(
    ("opening", "closing"), [("[Map](", ")"), ("[", "]"), ("(", ")")]
)
@pytest.mark.parametrize(
    ("gap", "kept_gap"),
    [("\n", ""), ("\r\n", ""), ("\t", ""), ("\u2028", ""), (" ", " "), (" \n\t", " ")],
)
def test_export_keeps_nested_delimiters_across_wrapped_links(
    opening, closing, gap, kept_gap
):
    addresses = _Addresses(report := Report(), "map", None, "Map")
    start = f"See {opening}https://maps.example/{opening[-1]}one"
    finish = f"{closing} for details."
    written = f"{start}{gap}two{closing}\n?token={SECRET}{finish}"
    kept = f"{start}{kept_gap}two{closing}{finish}"
    assert addresses.authored_in([written], "/links") == [kept]
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/links/0", "address_shortened")
    ]


@pytest.mark.parametrize("gap", [" ", "\t", "\n", "\r\n", "\u2028"])
@pytest.mark.parametrize(
    "inner",
    ["https://", "{gap}https://", "ht{gap}tps://", "https:{gap}//", "https:/{gap}/"],
)
def test_export_cuts_wrapped_user_info_in_a_nested_authority(gap, inner):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    scheme = inner.format(gap=gap)
    link = f"app:/view?redirect={scheme}u{gap}ser:{SECRET}@maps.example?k=1"
    draft = {"text": f"See {link} for details."}
    assert addresses.authored_in(draft, "/draft") == {
        "text": "See <unparsable URL> for details."
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    "prefix",
    [
        "app:/view?redirect=https://maps.example/x",
        "https://maps.example/?redirect=app:/x",
    ],
)
def test_a_query_after_a_nested_path_is_a_separate_address(prefix):
    assert author_address(f"{prefix} a:b@maps.example?token={SECRET}") == (
        f"{prefix} <unparsable URL>"
    )


@pytest.mark.parametrize("separator", ["/", "?", "#"])
def test_wrapped_password_after_a_literal_separator_is_still_removed(separator):
    written = f"https://user:p{separator}\ns:{SECRET}@maps.example?k=1"
    assert author_address(written) == "<unparsable URL>"


@pytest.mark.parametrize("count", [32, 256])
@pytest.mark.parametrize(
    "candidate",
    [
        "a:b?",
        "a :b?",
        "a: /b?",
        "a:b@maps.example?",
        "app:/view?redirect=https://maps.example/x",
        "https://maps.example/x?redirect=app:/view",
        "See https://maps.example/a\n?id=1 for the map.",
        "See app:/view\n?id=1 for the map.",
        "See app:/view\n?id=readonly for the map.",
    ],
)
def test_each_query_address_is_scanned_a_bounded_number_of_times(
    monkeypatch, count, candidate
):
    from app.modules.workspace import authored_text

    address_end = authored_text._address_end
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return address_end(*args, **kwargs)

    monkeypatch.setattr(authored_text, "_address_end", counted)
    written = f"{candidate} " * count
    assert author_address(written) == written
    assert calls <= (2 * len(written.split()) if "\n" in candidate else 3 * count)


@pytest.mark.parametrize("gap", [" ", "\n", "\t"])
def test_query_candidates_leave_later_credentials_for_redaction(gap):
    prefix = "a:b? " * 10
    written = f"{prefix}a:b?{gap}token={SECRET}"
    assert author_address(written) == prefix + "<unparsable URL>"
    written = f"{prefix}https://u{gap}ser:{SECRET}@maps.example?q=1"
    assert author_address(written) == prefix + "https://maps.example"
    written = f"{prefix}https://maps.example/?token={gap}a:b?x={SECRET}"
    assert author_address(written) == prefix + "https://maps.example/"
    written = f"https://maps.example/?token={SECRET}{gap}a:b?token={SECRET}"
    assert author_address(written) == f"https://maps.example/{gap}<unparsable URL>"


@pytest.mark.parametrize(
    "written",
    ["https://a.example/?q " + "_a " * 4000, "https://a.example/ _r " * 4000],
    ids=["one-link", "many-links"],
)
def test_unmatched_emphasis_does_not_rescan_the_line(monkeypatch, written):
    from app.modules.workspace import authored_text

    pattern = authored_text._MARKUP_RE
    scanned = 0

    class CountingPattern:
        def match(self, text, start):
            nonlocal scanned
            # Every opener here is unmatched, so the regex exhausts the suffix.
            scanned += len(text) - start
            return pattern.match(text, start)

    monkeypatch.setattr(authored_text, "_MARKUP_RE", CountingPattern())
    assert author_address(written) == written
    assert scanned <= 2 * len(written)


@pytest.mark.parametrize(
    "markup",
    [
        "{name} — {id}",
        "**[Map details](https://maps.example/list)**",
        "*[Map](https://maps.example/list)*",
        "- [Map](https://maps.example/list)",
        "## Map details",
        "© City GIS",
        "**Notes** for {name}",
        "_Map notes_ for {name}",
        "**Map notes** for {name}",
        "~~Map notes~~ for {name}",
        "`Map notes` for {name}",
        "<b>{name}</b> — {id}",
    ],
)
def test_popup_keeps_markup_following_a_signed_link(markup):
    addresses = _Addresses(report := Report(), "map", None, "Map")
    popup = {"template": f"View https://example.org/x?token={SECRET}\n{markup}"}
    assert addresses.authored_in(popup, "/popup_config") == {
        "template": f"View https://example.org/x\n{markup}"
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/popup_config/template", "address_shortened")
    ]


def test_export_shortens_a_wrapped_query_and_the_next_markdown_link():
    addresses = _Addresses(report := Report(), "map", None, "Map")
    popup = {
        "template": (
            "View https://maps.example/a?token=FIRST&id=3\n&sig=SECOND\n"
            "**[Map details](https://maps.example/list?id=3&key=THIRD)**"
        )
    }
    assert addresses.authored_in(popup, "/popup_config") == {
        "template": "View https://maps.example/a\n**[Map details](https://maps.example/list)**"
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/popup_config/template", "address_shortened")
    ]


@pytest.mark.parametrize(
    "query",
    [
        "?id=1\n&amp;sig=SECOND",
        "?id=1&amp;sig=SECOND",
        "?id=1\r\n&#38;s&#105;g=SECOND",
        "?id=1&#x26;%73i\ng&#61;SECOND",
        "&quest;id=1\n&amp;si&#x67;&equals;SECOND",
        "&#63;id=1&amp;layer=2\n&#38;sig=SECOND",
    ],
)
@pytest.mark.parametrize("quote", ['"', "'"])
def test_export_checks_the_html_attribute_as_the_reader_sees_it(query, quote):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    start = f"<a href={quote}https://maps.example/a"
    end = f"{quote}>Visit</a>"
    draft = {"text": start + query + end}
    assert addresses.authored_in(draft, "/draft") == {"text": start + end}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("See [Roads](", ")\n[Contact](mailto:team@example.org)"),
        ("See [Map](\n", "\n)"),
        ("路线已更新([地图](", ")仅供参考)。"),
        ("抽样结果见[地图](", ")（n=10）。"),
        ("|[Roads](", ")|n=10|"),
        ("**[Roads](", ")**(n=10)"),
        ("The map (**[Roads](", ")**) shows these data."),
        ("See ([Roads](", ")) for details."),
        ("Overview.\n\n[Map](", ' "Map title") for more.'),
        ("See [Roads](\n  ", ' "View roads") and more.'),
        ("[Roads](<", "> 'View roads')"),
        ("[Roads](", " (More roads))"),
        ("![Roads](", ")"),
        ("[Roads][id]\n\n[id]: ", ' "View roads"'),
        ("[Roads][id]\n\n[id]:\n  <", ">"),
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "?id=1&sig=SECOND",
        "?id=1&amp;sig=SECOND",
        "?id=1&#38;sig=SECOND",
        "&quest;id=1&#x26;%73i&#103;&equals;SECOND",
        r"?id=1&api\_key=SECOND",
    ],
)
def test_export_checks_markdown_destinations_without_changing_the_link(
    opening, closing, query
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    start = opening + "https://maps.example/a"
    plain = {"text": start + "?id=1&amp;layer=roads" + closing}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    draft = {"text": start + query + closing}
    assert addresses.authored_in(draft, "/draft") == {"text": start + closing}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("opening", "scheme", "path", "query", "closing"),
    [
        ('<a href="', "https://", "/a", "?id=1&amp;sig=FIRST&where=x<y", '">Map</a>'),
        ('<a href="', "https://", "/a", "?where=x<y>&sig=FIRST", '">Map</a>'),
        ("<a href = '", "https&#58;//", "/a", "?id=1&amp;sig=FIRST", "'>Map</a>"),
        ("<a href=", "https://", "/a", "?sig=FIRST", ' title="Road">Map</a>'),
        ('<a href="', "https&colon;//", "/a", "?sig=FIRST", '">Map</a>'),
        (
            "<a href=",
            "https:&#47;&sol;",
            "/a",
            "&quest;sig=FIRST",
            ' title="Road">Map</a>',
        ),
        ("**[Map](", "https://", r"/a\)b", "?sig=FIRST", ")**"),
        ("[Map](", "https&colon;//", r"/a\(b", "?id=1&amp;sig=FIRST", ' "Map")'),
        ("[Map](<", "https&#x3a;&#47;/", "/a&#40;b", "&#63;sig=FIRST", ">)"),
        ("[Map](<", "https://", r"/a\<b\>", "&quest;sig=FIRST", ">)"),
        ("[Map][m]\n\n[m]: ", "https://", r"/a\)b", "?sig=FIRST", ' "Map"'),
        ("[Map][m]\n\n[m]:\n  <", "https:&sol;&sol;", "/a", "?sig=FIRST", ">"),
    ],
)
@pytest.mark.parametrize("user", ["", "name@", "name&#64;"])
def test_export_keeps_source_delimiters_around_each_address(
    opening, scheme, path, query, closing, user
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    before = "See " + opening + scheme
    target = "maps.example" + path
    after = closing + "\n[Data](https://maps.example/b"
    plain = {"text": before + target + "?id=1&amp;layer=roads" + after + ") today."}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    draft = {"text": before + user + target + query + after + "?sig=SECOND) today."}
    assert addresses.authored_in(draft, "/draft") == {
        "text": before + target + after + ") today."
    }
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ('<a href="', '">Map</a>'),
        ("<a href=", ' title="Roads">Map</a>'),
        ("[Map](", ' "Roads")'),
        ("[Map][m]\n\n[m]: <", ">"),
    ],
)
@pytest.mark.parametrize(
    "scheme", ["&#104;&#116;&#116;&#112;&#115;", "&#x68;&#x74;&#x74;&#x70;&#x73;"]
)
@pytest.mark.parametrize("user", ["", "name&#64;"])
def test_export_checks_numeric_scheme_letters_in_link_destinations(
    opening, closing, scheme, user
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    before = "See " + opening + scheme + "&#58;&#47;&#47;"
    path = "maps.example/a&#45;b"
    after = closing + " today."
    plain = {"text": before + path + "&#63;id=3" + after}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    signed = {"text": before + user + path + "&#63;sig=FIRST" + after}
    assert addresses.authored_in(signed, "/draft") == {"text": before + path + after}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


def test_export_recognizes_an_address_without_literal_url_delimiters():
    written = "[Map](https&colon;&sol;&sol;maps.example&quest;sig&equals;FIRST)"
    assert author_address(written) == "[Map](https&colon;&sol;&sol;maps.example)"


@pytest.mark.parametrize(
    ("before", "between", "after"),
    [
        ('<a title="', ",", '">Map</a>'),
        ("<img alt='Map ", ";", "'>"),
        ('See url="', ",", '" today.'),
        ("See url=", ",", " today."),
        ("Data=", ",", " today."),
        ("<a href=https://example.org/?view=roads>Data=", ",", "</a>"),
        ('See Data="', ",", '" today.'),
        ("|", "|_[Data](", ")_|"),
        ("See links = '", " and ", "' today."),
        ("|Map|Data|\n|---|---|\n|", "|[Data](", ")|"),
        ("See ", "**[Data](", ")** today."),
        ("[Map ", "](", ") today."),
    ],
)
@pytest.mark.parametrize("first_signed", [True, False])
@pytest.mark.parametrize("query", ["?sig=FIRST", "?id=1&amp;sig=FIRST"])
def test_export_treats_nearby_links_in_one_field_independently(
    before, between, after, first_signed, query
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    first = before + "https://maps.example/a"
    second = between + "https://data.example/q"
    plain = {"text": first + "?id=3" + second + "?id=1" + after}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    if first_signed:
        written = first + query + second + "?id=1" + after
        kept = first + second + "?id=1" + after
    else:
        written = first + "?id=3" + second + query + after
        kept = first + "?id=3" + second + after
    assert addresses.authored_in({"text": written}, "/draft") == {"text": kept}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("<a href=", ">Map</a>"),
        ("<a href=", ' title="Roads" target=_blank>Map</a>'),
        ("<a href=", '\ndownload title="Roads">Map</a>'),
        ("<a href=", "\tHIDDEN>Map</a>"),
        ('<a href="', '" title="Roads">Map</a>'),
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "?token=FIRST&where=NAME='York'&sig=SECOND",
        "?token=FIRST&where=POP<100&sig=SECOND",
        "?where=POP<100&amp;sig=SECOND",
        "?where=POP&lt;=100&#38;sig&#61;SECOND",
        "?url=https://data.example/layer?where=POP<100&sig=SECOND",
        "?token&#61;FIRST",
        "?token&#61;\nfirst",
        "?token=FIRST\nSECOND",
        "?token=FIRST&where=NAME='New York'",
        "?token=FIRST&si\ng=SECOND",
        "?layer=roads&amp;\n\nsig=SECOND",
        "?token=FIRST&where=NAME='New York'&amp;sig=SECOND",
        "?token=\nFIRST",
        "?token=FIRST\r\n&sig=SECOND",
    ],
)
def test_export_cuts_the_query_inside_a_link_attribute(opening, closing, query):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    start = opening + "https://maps.example/view"
    plain = {"text": start + "?where=NAME='New York'&layer=roads" + closing}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    signed = {"text": start + query + closing}
    assert addresses.authored_in(signed, "/draft") == {"text": start + closing}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("opening", "closing"), [("See ", " today."), ("[Map](", ' "Roads") today.')]
)
@pytest.mark.parametrize("separator", [",", ";", "|"])
@pytest.mark.parametrize(
    "query",
    ["&sig=SECOND", "&amp;si\ng=SECOND", "&sig\n=\nSECOND", "&#38;sig&#61;SECOND"],
)
def test_export_checks_wrapped_parameters_after_a_list_of_urls(
    opening, closing, separator, query
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    start = opening + "https://maps.example/view"
    sources = f"?sources=https://a.example/a{separator}https://b.example/b\n"
    plain = {"text": start + sources + "&view=roads" + closing}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    signed = {"text": start + sources + query + closing}
    assert addresses.authored_in(signed, "/draft") == {"text": start + closing}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("tail", "kept"),
    [
        ("\n& more", "\n& more"),
        ("\n&copy; City GIS", "\n&copy; City GIS"),
        ("\n&amp; roads", "\n&amp; roads"),
        ("\n?sig=SECOND", ""),
    ],
)
def test_export_keeps_separate_links_before_a_wrapped_line(tail, kept):
    first = "https://maps.example/view"
    second = "https://data.example/roads"
    written = f"{first}?token=FIRST,{second}{tail}"
    assert author_address(written) == first + "," + second + kept


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\t"])
@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("prefix", ["?", "?layer=sites&"])
@pytest.mark.parametrize("separator", ["&", "&amp;"])
@pytest.mark.parametrize(
    ("before", "after"), [("See ", " today."), ("[Roads](", ' "Roads layer") today.')]
)
def test_export_checks_a_wrapped_query_across_a_quoted_redirect(
    gap, quote, prefix, separator, before, after
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    start = before + "https://maps.example/a"
    link = f"{start}{prefix}{gap}redirect={quote}https://data.example/b{quote}{gap}"
    plain = {"text": link + separator + "view=roads" + after}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    signed = {"text": link + separator + "sig=FIRST" + after}
    assert addresses.authored_in(signed, "/draft") == {"text": start + after}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('<img alt="', '">'),
        ('Data="', '" today.'),
        ("[Roads](", ' "Roads layer") today.'),
    ],
)
def test_export_checks_encoded_parameters_after_a_quoted_redirect(before, after):
    start = before + "https://maps.example/a"
    redirect = "?\nredirect='https://data.example/b'\n\n&amp;"
    assert author_address(start + redirect + "sig=FIRST" + after) == start + after
    plain = start + redirect + "view=roads" + after
    assert author_address(plain) == plain


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\t", " "])
@pytest.mark.parametrize(
    ("second", "expected"), [("?id=1", "?id=1"), ("?id=1&amp;sig=SECOND", "")]
)
def test_export_keeps_a_quoted_link_assignment_after_a_signed_address(
    gap, second, expected
):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    first = "See https://maps.example/a"
    label = gap + 'Data="https://data.example/b'
    tail = '" today.'
    plain = {"text": first + "?id=2" + label + "?id=1" + tail}
    assert addresses.authored_in(plain, "/draft") == plain
    assert report.entries == []

    signed = {"text": first + "?sig=FIRST" + label + second + tail}
    kept = first + label + expected + tail
    assert addresses.authored_in(signed, "/draft") == {"text": kept}
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/text", "address_shortened")
    ]


def test_export_keeps_the_link_before_an_encoded_query_in_a_title():
    before = '<a title="See https://maps.example/a?id=3 and https://data.example/b'
    after = '">Map</a>'
    assert author_address(before + "&quest;sig=FIRST" + after) == before + after


def test_export_keeps_encoded_scheme_delimiters_in_a_quoted_list():
    written = 'links="https://maps.example/a?sig=FIRST,https&colon;//maps.example/b&quest;id=1"'
    assert author_address(written) == (
        'links="https://maps.example/a,https&colon;//maps.example/b&quest;id=1"'
    )


def test_export_preserves_a_title_before_a_link_with_a_nested_query():
    before = '<a title="See https://maps.example/a?sig=FIRST then read on" '
    link = 'href="https://maps.example/b'
    query = (
        "?where=x<y>&amp;sources=https://a.example/a,https://b.example/b&amp;sig=SECOND"
    )
    after = '">Map</a>'
    assert author_address(before + link + query + after) == (
        '<a title="See https://maps.example/a then read on" ' + link + after
    )


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (
            '<a href="https://maps.example/a?id=1&amp;sig=FIRST\n[Data](https://maps.example/b?sig=SECOND)',
            '<a href="https://maps.example/a\n[Data](https://maps.example/b)',
        ),
        (
            'url="https://maps.example/a?id=1&amp;sig=FIRST\nSECOND today."',
            'url="https://maps.example/a today."',
        ),
        (
            "See url=https://maps.example/a?sig=FIRST,https://maps.example/b?sig=SECOND.",
            "See url=https://maps.example/a,https://maps.example/b.",
        ),
        (
            '[WFS](https://maps.example/wfs?sig=SECOND&CQL_FILTER=BBOX(geom,1,2,3,4) "Roads")',
            '[WFS](https://maps.example/wfs "Roads")',
        ),
        (
            "[WFS](<https://maps.example/wfs?sig=SECOND&CQL_FILTER=type='road'>)",
            "[WFS](<https://maps.example/wfs>)",
        ),
        (
            "See [Map](\nhttps://maps.example/a?sig=SECOND\n) for details.",
            "See [Map](\nhttps://maps.example/a\n) for details.",
        ),
        (
            "See [Map]( https://maps.example/a?sig=SECOND ) for details.",
            "See [Map]( https://maps.example/a ) for details.",
        ),
        (
            r"See ([Roads](https://maps.example/a?id=1&amp;sig=FIRST\)SECOND)) for details.",
            "See ([Roads](https://maps.example/a)) for details.",
        ),
        (
            "[Roads](https://maps.example/a&#40;b?id=1&amp;sig=SECOND)",
            "[Roads](https://maps.example/a&#40;b)",
        ),
        (
            "[Roads](https://maps.example/a?id=1&amp;sig=SECOND) and "
            "[Data](https://data.example/b?token=FIRST)",
            "[Roads](https://maps.example/a) and [Data](https://data.example/b)",
        ),
        (
            "请查看[地图](https://maps.example/a_(east)?id=1\n&amp;sig=SECOND)了解详情。",
            "请查看[地图](https://maps.example/a_(east))了解详情。",
        ),
        (
            "请查看[地图](https://maps.example/a?sig=SECOND)了解详情。",
            "请查看[地图](https://maps.example/a)了解详情。",
        ),
        (
            "请查看[地图](https://maps.example/a?id=1\n&sig=SECOND)了解详情。",
            "请查看[地图](https://maps.example/a)了解详情。",
        ),
        (
            '<a href="https://maps.example/layers/\ncity:roads?sig=SECOND">Visit</a>',
            '<a href="https://maps.example/layers/city:roads">Visit</a>',
        ),
        (
            "[Roads](https://maps.example/layers/\ncity:roads?layer=1\n&sig=SECOND)"
            "[Contact](mailto:team@example.org)",
            "[Roads](https://maps.example/layers/city:roads)[Contact](mailto:team@example.org)",
        ),
        (
            "请查看[地图](https://maps.example/a?sig=SECOND)了解详情(地图)。",
            "请查看[地图](https://maps.example/a)了解详情(地图)。",
        ),
        (
            '<a href="\nhttps://maps.example/a?id=1\n&amp;sig=SECOND">Visit</a>',
            '<a href="\nhttps://maps.example/a">Visit</a>',
        ),
        (
            '<a href=https://maps.example/A&#32;B?id=1&amp;sig=SECOND title="A">Visit</a>',
            '<a href=https://maps.example/A&#32;B title="A">Visit</a>',
        ),
        (
            '<a href="https://maps.example/A&amp;B&quot;C?layer=1&amp;sig=SECOND">Visit</a>',
            '<a href="https://maps.example/A&amp;B&quot;C">Visit</a>',
        ),
        (f"Open app:/open?token={SECRET} now.", "Open <unparsable URL> now."),
        (
            "Visit https://maps.example or [@team](https://team.example.org?sig=SECOND)",
            "Visit https://maps.example or [@team](https://team.example.org)",
        ),
        (
            "Visit https://maps.example or **[@team](https://team.example.org?sig=SECOND)**",
            "Visit https://maps.example or **[@team](https://team.example.org)**",
        ),
        (
            "See https://maps.example/a?view=map for the map.\n"
            "For the data use app:/view\n?layer=city\n&sig=SECOND today.",
            "See https://maps.example/a?view=map for the map.\n"
            "For the data use <unparsable URL> today.",
        ),
        (
            "See https://maps.example/a?id=readonly and then open "
            "demo:/\n/view\n?layer=city\n&sig=SECOND today.",
            "See https://maps.example/a?id=readonly and then open demo://view today.",
        ),
        ("https://ana.lee:123/rest@2x.example", "<unparsable URL>"),
        (f"https://[2001:db8::1]/@team?token={SECRET}", "<unparsable URL>"),
        ("https://zzSEC\n Ret\nzz@a.example", "https://a.example"),
        ("https://user zzSEC RETzz@a.example", "https://a.example"),
        ("https://user.example:123\n@maps.example", "https://maps.example"),
        ("https://user.example:123\r\nextra@maps.example", "https://maps.example"),
        ("https://user.example:123\nextra\n@maps.example", "https://maps.example"),
        ("https://user.example:123\n45 67 89@maps.example", "https://maps.example"),
        ("https://user.example:123 more RETzz@maps.example", "https://maps.example"),
        ("https://user.example:123\tmore@maps.example", "https://maps.example"),
        ("https://user.example:123\nextra@maps.example.", "https://maps.example."),
        ("https://élise.example:123\nmore@maps.example", "https://maps.example"),
        (
            "See https://maps.example/a?token=FIRST= today.",
            "See https://maps.example/a today.",
        ),
        (
            "See https://maps.example/map?token=zzSEC\nretzz, then continue.",
            "See https://maps.example/map, then continue.",
        ),
        (
            "See https://maps.example/map?token=zzSEC\n1234. Continue.",
            "See https://maps.example/map. Continue.",
        ),
        (
            "See https://maps.example/map?token=zzSEC\nretzz: continue.",
            "See https://maps.example/map: continue.",
        ),
        (
            "See https://maps.example/map?token=zzSEC in the map.",
            "See https://maps.example/map in the map.",
        ),
        (
            "Voir https://maps.example/map?token=zzSEC\r\n\r\ntexte de la carte.",
            "Voir https://maps.example/map\r\n\r\ntexte de la carte.",
        ),
        (
            "图 https://maps.example/map?token=zzSEC\n\n第二段。",
            "图 https://maps.example/map\n\n第二段。",
        ),
        (
            "See https://maps.example/map?token=zzSEC\u2029more details.",
            "See https://maps.example/map\u2029more details.",
        ),
        (
            "See https://maps.example/map?token=zzSEC\nKontakt: karten@example.org",
            "See https://maps.example/map\nKontakt: karten@example.org",
        ),
        (
            f"See (https://u:{SECRET})@maps.example/map) today.",
            "See (https://maps.example/map) today.",
        ),
        (
            f"[Map](https://u:{SECRET})!@maps.example/map) today.",
            "[Map](https://maps.example/map) today.",
        ),
        (
            f"See 'https://u:{SECRET}'@maps.example/map' today.",
            "See 'https://maps.example/map' today.",
        ),
        (
            f"See (https://a.example/go?u=https://u:{SECRET})@maps.example/map) today.",
            "See (https://a.example/go) today.",
        ),
        (
            f"See (https://u:{SECRET})\n@maps.example/map) today.",
            "See (https://maps.example/map) today.",
        ),
        (
            f"See (https://maps.example/a)?token={SECRET}) today.",
            "See (https://maps.example/a)) today.",
        ),
        (
            f"See (https://maps.example/plan%28east).pdf?token={SECRET}) today.",
            "See (https://maps.example/plan%28east).pdf) today.",
        ),
        (
            f"See (https://maps.example/plan%28east)[1].pdf?token={SECRET}) today.",
            "See (https://maps.example/plan%28east)[1].pdf) today.",
        ),
        (
            "[Map](https://maps.example/a?sig=FIRST)SECOND==)",
            "[Map](https://maps.example/a)",
        ),
        (
            f"[Plan](https://maps.example/%28a)/v2/file?x=y&sig={SECRET})"
            f"[List](https://maps.example/list?key={SECRET})",
            "[Plan](https://maps.example/%28a)/v2/file)[List](https://maps.example/list)",
        ),
        (
            f"See (https://maps.example/%28a)-draft?token={SECRET}),maps@example.org.",
            "See (https://maps.example/%28a)-draft),maps@example.org.",
        ),
        (
            "See (https://maps.example/map?token=zzSEC)RETzz) today.",
            "See (https://maps.example/map) today.",
        ),
        (
            "See (https://maps.example/map?token=zzSEC)RETzz today.",
            "See (https://maps.example/map today.",
        ),
        (
            "See (https://maps.example/map?token=zzSEC)-RETzz),maps@example.org.",
            "See (https://maps.example/map),maps@example.org.",
        ),
        (
            f'<a href="https://maps.example/%28a).pdf?token={SECRET}">Plan</a>',
            '<a href="https://maps.example/%28a).pdf">Plan</a>',
        ),
        (
            f"See (https://maps.example:8443),https://other.example/data?token={SECRET}.",
            "See (https://maps.example:8443),https://other.example/data.",
        ),
        (
            f"[Map](https://a.example/map?token={SECRET})&[Data](https://a.example/data)",
            "[Map](https://a.example/map)&[Data](https://a.example/data)",
        ),
        (
            f"See [https://[2001:db8::1]/map?token={SECRET}] here.",
            "See [https://[2001:db8::1]/map] here.",
        ),
        (
            "https://maps.example/map?token={{token}} [GeoJSON](https://maps.example/data)",
            "https://maps.example/map [GeoJSON](https://maps.example/data)",
        ),
        (
            f"https://maps.example/map?token={SECRET}\n[GeoJSON file](https://maps.example/data?sig={SECRET})",
            "https://maps.example/map\n[GeoJSON file](https://maps.example/data)",
        ),
        (
            "Map https://a.example/map?token={{token}}\n\nGeoJSON\n\nDownload the file.",
            "Map https://a.example/map\n\nGeoJSON\n\nDownload the file.",
        ),
        (
            f"Layers: https://a.example/x?token={SECRET},https://b.example/q?id=3.",
            "Layers: https://a.example/x,https://b.example/q?id=3.",
        ),
        (
            f"https://a.example/x?token={SECRET};https://b.example/q?sig={SECRET}",
            "https://a.example/x;https://b.example/q",
        ),
        (
            f"Layers: https://a.example/x?token={SECRET},https://b.example/q.",
            "Layers: https://a.example/x,https://b.example/q.",
        ),
        (
            f"https://a.example/?sources=https://b.example/z,https://c.example/z&token={SECRET}",
            "https://a.example/",
        ),
        (
            f"https://a.example/?sources=https://b.example/z;https://c.example/z&token={SECRET}",
            "https://a.example/",
        ),
        (
            f'[Map](https://a.example/x?token={SECRET} "GeoJSON file")',
            '[Map](https://a.example/x "GeoJSON file")',
        ),
        (
            f"[Map](https://a.example/x?token={SECRET} 'GeoTIFF file')",
            "[Map](https://a.example/x 'GeoTIFF file')",
        ),
        (
            f"图 https://a.example/x?token={SECRET}。另见https://b.example/?id=2。",
            "图 https://a.example/x。另见https://b.example/?id=2。",
        ),
        (
            f"图 https://a.example/x?token={SECRET}。另见https://b.example/?sig={SECRET}。",
            "图 https://a.example/x。另见https://b.example/。",
        ),
        (
            f"<p>图 https://a.example/x?token={SECRET}。</p>",
            "<p>图 https://a.example/x。</p>",
        ),
        (
            f"WMS: https://GIS.example:8080/wms?service=WMS&token={SECRET} (EPSG:4326).",
            "WMS: https://GIS.example:8080/wms (EPSG:4326).",
        ),
        (
            f"https://a.example/x?title=图。地图&token={SECRET}",
            "https://a.example/x",
        ),
        (
            f"图 https://a.example/x?token={SECRET}。第二段",
            "图 https://a.example/x。第二段",
        ),
    ],
    ids=lambda _: "case",
)
def test_export_reports_each_changed_text_once(written, kept):
    addresses = _Addresses(report := Report(), "story", None, "Text")
    assert addresses.authored_in([{"text": written}], "/draft") == [{"text": kept}]
    assert [(e["field"], e["code"]) for e in report.entries] == [
        ("/draft/0/text", "address_shortened")
    ]


@pytest.mark.parametrize(
    "place",
    [
        lambda text: {"popup": {"template": text}},
        lambda text: {"label_prefix": text, "button": {"label": text}},
        lambda text: {"builder": {"categories": [{"value": 1, "label": text}]}},
        lambda text: {"rules": [["==", ["get", "a"], text], 3, None]},
        lambda text: {
            "chapters": [
                {
                    "title": text,
                    "blocks": [
                        {"config": {"title": text, "alt": text, "caption": text}}
                    ],
                }
            ]
        },
    ],
    ids=["template", "label", "deep", "list", "story"],
)
def test_every_text_in_a_config_keeps_its_words(place):
    """Wherever the text sits, only its signed link is cut, and that is reported."""
    addresses = _Addresses(report := Report(), "map", None, "Texts")
    plain = (
        "Größe „Zürich“ <b>fett</b> [Seite](https://example.org/p?id=3&lang=de#top)"
        "\n\nZeile zwei: 中文说明 {name}\tEnde"
    )
    signed = "Zeile [Datei](https://example.org/x.pdf{}) und mehr\n\nZeile zwei"

    assert addresses.authored_in(place(plain), "/config") == place(plain)
    assert report.entries == []

    cut = addresses.authored_in(
        place(signed.format(f"?id=3&token={SECRET}")), "/config"
    )
    assert cut == place(signed.format(""))
    assert {e["code"] for e in report.entries} == {"address_shortened"}
    assert len(report.entries) == json.dumps(cut).count("example.org")


async def test_texts_with_links_arrive_as_written(world, test_db_session):
    """One signed link among them is cut, and each cut is in the report."""
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    plain = "See https://example.org/p?id=3#top.\r\n\r\nThe second paragraph.\n"
    signed = "First https://example.org/p?token={}.\n\nThe second paragraph."
    cut = signed.replace("?token={}", "")
    signed = signed.format(SECRET)
    map_ = Map(
        name="Texts",
        created_by=admin,
        bookmarks=[{"name": plain}, {"name": signed}],
    )
    test_db_session.add(map_)
    await test_db_session.flush()
    layer = MapLayer(
        map_id=map_.id,
        dataset_id=dataset.id,
        sort_order=0,
        paint={},
        layout={},
        label_config={"plain": plain, "signed": signed},
        popup_config={"plain": plain, "signed": signed},
    )
    story = Story(
        title="Texts",
        created_by=admin,
        draft={"chapters": [{"blocks": [{"text": plain}, {"text": signed}]}]},
    )
    test_db_session.add_all([layer, story])
    await test_db_session.flush()
    map_id, layer_id, story_id = map_.id, layer.id, story.id
    made["maps"].append(map_id)
    made["stories"].append(story_id)
    await test_db_session.commit()

    report = Report()
    scope = await resolve_scope(test_db_session, [map_id, story_id])
    catalog = await read_catalog(test_db_session, scope)
    objects = Objects(catalog, uuid.uuid4(), report)
    map_object = objects.map(catalog.maps[0], {})
    story_object = objects.story(catalog.stories[0], {})

    assert map_object["bookmarks"] == [{"name": plain}, {"name": cut}]
    [layer_object] = map_object["layers"]
    texts = {"plain": plain, "signed": cut}
    assert layer_object["label_config"] == texts
    assert layer_object["popup_config"] == texts
    [chapter] = story_object["draft"]["chapters"]
    assert chapter["blocks"] == [{"text": plain}, {"text": cut}]
    where = f"/layers/{layer_id}"
    assert {e["field"] for e in report.entries if e["code"] == "address_shortened"} == {
        "/bookmarks/1/name",
        f"{where}/label_config/signed",
        f"{where}/popup_config/signed",
        "/draft/chapters/0/blocks/1/text",
    }


@pytest.mark.parametrize(
    ("kind", "format_", "asset_uri", "managed"),
    [
        ("raster_dataset", "geotiff", "rasters/managed/source.cog.tif", True),
        ("vrt_dataset", "vrt", "rasters/managed/mosaic.vrt", True),
        ("raster_dataset", "geotiff", "https://rasters.example/source.tif", False),
    ],
)
async def test_raster_export_keeps_external_downloads(
    world, test_db_session, kind, format_, asset_uri, managed
):
    admin, made = world
    dataset = await create_raster_dataset(
        test_db_session,
        created_by=admin,
        record_type=kind,
        create_raster_asset=True,
        raster_asset_kwargs={
            "asset_uri": asset_uri,
            "storage_backend": "local" if managed else "remote",
        },
    )
    made["datasets"].append(dataset.id)
    mirror = f"https://mirror.example/survey.{format_}"
    for url in (asset_uri, mirror):
        test_db_session.add(
            RecordDistribution(
                record_id=dataset.record_id,
                distribution_type="download",
                format=format_,
                url=url,
                auto_generated=False,
            )
        )
    await test_db_session.flush()

    scope = await resolve_scope(test_db_session, [dataset.id])
    catalog = await read_catalog(test_db_session, scope)
    [row] = catalog.datasets
    exported = Objects(catalog, uuid.uuid4(), Report()).dataset(
        row, table=None, files={}, member_rasters={}
    )
    expected = {mirror} if managed else {asset_uri, mirror}
    assert {d["url"] for d in exported["record"]["distributions"]} == expected


async def test_export_ignores_text_columns_and_match_labels(world, test_db_session):
    admin, made = world
    dataset = await create_dataset(test_db_session, created_by=admin)
    made["datasets"].append(dataset.id)
    map_ = Map(name="Icon references", created_by=admin)
    test_db_session.add(map_)
    await test_db_session.flush()
    made["maps"].append(map_.id)
    test_db_session.add(
        MapLayer(
            map_id=map_.id,
            dataset_id=dataset.id,
            sort_order=0,
            layout={
                "icon-image": [
                    "match",
                    ["get", "column"],
                    ["label", "other"],
                    "geolens:bus",
                    "car",
                ],
                "text-field": "caption",
            },
            paint={"line-pattern": "stripe", "line-color": "red"},
            style_config={
                "builder": {"symbol": {"icon_image": "plane"}},
                "symbol": {
                    "iconImage": "boat",
                    "categoryColumn": "mode",
                    "categories": [{"value": "bike", "icon": "cycle"}],
                },
            },
            label_config={"column": "district"},
        )
    )
    await test_db_session.flush()

    references = {"bus", "car", "stripe", "plane", "boat", "cycle"}
    unrelated = {
        "column",
        "label",
        "other",
        "caption",
        "red",
        "mode",
        "bike",
        "district",
    }
    icons = {slug: {"id": uuid.uuid4()} for slug in references | unrelated}
    scope = await resolve_scope(test_db_session, [map_.id])
    catalog = await read_catalog(test_db_session, scope)
    [row] = catalog.maps
    exported = Objects(catalog, uuid.uuid4(), Report()).map(row, icons)

    [layer] = exported["layers"]
    assert layer["icon_ids"] == sorted(str(icons[slug]["id"]) for slug in references)


async def test_export_includes_icons_in_formatted_text(world, test_db_session):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    map_ = Map(name="Formatted labels", created_by=admin)
    test_db_session.add(map_)
    await test_db_session.flush()
    map_id = map_.id
    made["maps"].append(map_id)
    storage = get_storage()
    assets = {}
    try:
        for name, color in (("bus", "red"), ("station", "blue"), ("caption", "gray")):
            icon_id = uuid.uuid4()
            slug = f"{name}-{icon_id.hex[:8]}"
            key = f"maps/icons/{icon_id}.svg"
            content = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1">'
                f'<rect width="1" height="1" fill="{color}"/></svg>'
            ).encode()
            assets[name] = (icon_id, slug, key, content)
            await storage.put(key, content)
            test_db_session.add(
                MapIconAsset(
                    id=icon_id,
                    name=name,
                    slug=slug,
                    media_type="image/svg+xml",
                    storage_key=key,
                    size_bytes=len(content),
                    created_by=admin,
                )
            )
        bus, station, caption = (
            assets[name][1] for name in ("bus", "station", "caption")
        )
        layout = {
            "text-field": [
                "format",
                ["image", f"geolens:{bus}"],
                {},
                [
                    "let",
                    "station",
                    ["image", f"geolens:{station}"],
                    [
                        "case",
                        ["has", "express"],
                        ["var", "station"],
                        ["image", "marker"],
                    ],
                ],
                {},
                caption,
                {"text-font": ["literal", [caption]]},
            ]
        }
        test_db_session.add(
            MapLayer(
                map_id=map_id,
                dataset_id=dataset.id,
                sort_order=0,
                paint={},
                layout=layout,
            )
        )
        ids = await queue(test_db_session, admin, [map_id])
        await run(ids)

        assert (await state(test_db_session, ids[0])).status == "ready"
        files = await read_package(test_db_session, ids[0])
        manifest, objects = check(files)
        [layer] = objects[f"objects/maps/{map_id}.json"].layers
        assert layer.layout == layout
        expected = {assets[name][0]: assets[name][3] for name in ("bus", "station")}
        assert set(layer.icon_ids) == expected.keys()
        icons = objects["objects/icons.json"].icons
        icon_paths = {entry.path for entry in manifest.files if "icon" in entry.roles}
        assert icon_paths == {icon.file for icon in icons}
        assert {icon.id: files[icon.file] for icon in icons} == expected
    finally:
        await test_db_session.rollback()
        for icon_id, _, key, _ in assets.values():
            await storage.delete(key)
            await test_db_session.execute(
                delete(MapIconAsset).where(MapIconAsset.id == icon_id)
            )
        await test_db_session.commit()


@pytest.mark.parametrize(
    "sections",
    [
        [["image", "geolens:bus"]],
        ["caption", ["image", "geolens:bus"]],
        [["image", "geolens:bus"], {"stops": [[0, ["image", "option"]]]}],
    ],
    ids=["single-image", "caption-then-image", "skip-options"],
)
def test_export_accepts_formatted_text_with_optional_options(sections):
    assert visit_icons({"text-field": ["format", *sections]}, {}, None) == {"bus"}


def test_export_follows_only_used_icon_bindings():
    expression = [
        "let",
        "choice",
        [
            "case",
            ["==", ["get", "vehicle"], "label"],
            ["image", "geolens:train"],
            ["image", "ferry"],
        ],
        "unused",
        "unused-icon",
        "input",
        "input-icon",
        "hidden",
        "shadowed-icon",
        [
            "let",
            "first",
            ["var", "choice"],
            "hidden",
            ["get", "dynamic"],
            [
                "let",
                "alias",
                ["var", "first"],
                [
                    "match",
                    ["var", "input"],
                    "label",
                    [
                        "coalesce",
                        ["var", "alias"],
                        ["var", "choice"],
                        ["var", "hidden"],
                        ["image", "geolens:marker"],
                    ],
                    ["var", "alias"],
                ],
            ],
        ],
    ]
    assert visit_icons({"icon-image": expression}, {}, None) == {"train", "ferry"}


async def test_large_scope_includes_a_pending_archive(world, test_db_session):
    admin, made = world
    dataset = await create_dataset(test_db_session, created_by=admin)
    made["datasets"].append(dataset.id)
    test_db_session.add(
        IngestJob(
            dataset_id=dataset.id,
            created_by=admin,
            status="complete",
            user_metadata={ARCHIVE_PENDING_METADATA_KEY: True},
        )
    )
    await test_db_session.flush()
    # One more id than asyncpg allows as separate statement arguments.
    ids = frozenset(uuid.uuid4() for _ in range(32_767)) | {dataset.id}
    catalog = await read_catalog(test_db_session, Scope(ids, frozenset(), frozenset()))
    assert [row["id"] for row in catalog.datasets] == [dataset.id]
    assert catalog.owed == {dataset.id}


async def test_archive_stays_owed_after_the_pending_flag_clears(world, test_db_session):
    admin, made = world
    dataset = await create_dataset(test_db_session, created_by=admin)
    made["datasets"].append(dataset.id)
    scope = Scope(frozenset({dataset.id}), frozenset(), frozenset())
    cleanup = {"reaps_staged_upload": True}
    key = f"originals/{dataset.id}/points.geojson"
    job = IngestJob(
        dataset_id=dataset.id,
        created_by=admin,
        status="complete",
        user_metadata={PUBLISH_FOLLOWUPS_FIELD: {**cleanup, "archive_key": key}},
    )
    test_db_session.add(job)
    await test_db_session.flush()
    assert (await read_catalog(test_db_session, scope)).owed == {dataset.id}

    job.user_metadata = {PUBLISH_FOLLOWUPS_FIELD: cleanup}
    await test_db_session.flush()
    assert not (await read_catalog(test_db_session, scope)).owed


async def test_estimating_more_tables_does_not_add_queries(world, test_db_session):
    admin, made = world
    expected_bytes = 0
    for kind in ("vector_dataset", "table", "vector_dataset", "pointcloud_dataset"):
        name = table_name("Quoted Table")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin,
            table_name=name,
            record_type=kind,
            visibility="private",
        )
        made["datasets"].append(dataset.id)
        await test_db_session.execute(
            text(f'CREATE TABLE data."{name}" AS SELECT 1 AS gid')
        )
        if kind != "pointcloud_dataset":
            expected_bytes += await test_db_session.scalar(
                text("SELECT pg_total_relation_size(CAST(:name AS regclass))"),
                {"name": f'data."{name}"'},
            )
    missing = await create_dataset(
        test_db_session, created_by=admin, record_type="table"
    )
    made["datasets"].append(missing.id)

    async def measured(ids):
        scope = await resolve_scope(test_db_session, ids)
        return await _count_queries(
            test_db_session,
            lambda: estimate(test_db_session, scope, include_originals=False),
        )

    single, one = await measured(made["datasets"][:1])
    batch, many = await measured(made["datasets"])
    assert batch.estimated_bytes == expected_bytes > single.estimated_bytes > 0
    assert (batch.datasets, batch.files) == (5, 9)
    assert batch.owners.count((admin, True)) == 4
    assert batch.owners.count((admin, False)) == 1
    assert many == one


async def test_approval_receives_exact_integer_asset_bytes(
    world, test_db_session, monkeypatch
):
    admin, made = world
    dataset = await create_dataset(
        test_db_session, created_by=admin, record_type="pointcloud_dataset"
    )
    made["datasets"].append(dataset.id)
    size = 2**53 + 1
    test_db_session.add(
        DatasetAsset(
            dataset_id=dataset.id, key="pointcloud", href="points.laz", size_bytes=size
        )
    )
    estimates = []

    class Policy:
        async def review(self, db, request):
            estimates.append(request.estimated_bytes)
            return WorkspaceTransferRefusal("not_approved", "Ask first.")

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Policy())
    ids = await queue(test_db_session, admin, [dataset.id])
    await run(ids)
    [byte_count] = estimates
    assert isinstance(byte_count, int)
    assert json.loads(json.dumps(byte_count)) == size


async def test_only_whole_workspace_includes_empty_collections(world, test_db_session):
    admin, _ = world
    live = Collection(name=f"Empty {uuid.uuid4()}", created_by=admin)
    imported = WorkspaceImport(
        package_digest=uuid.uuid4().hex * 2, format_version="1.0", status="complete"
    )
    test_db_session.add_all([live, imported])
    await test_db_session.flush()
    held = WorkspaceImportItem(
        import_id=imported.id,
        kind="collection",
        source_id=uuid.uuid4(),
        target_id=uuid.uuid4(),
        name="Held",
        status="held",
        intended={"owner": str(admin), "datasets": []},
    )
    test_db_session.add(held)
    await test_db_session.flush()

    whole = await resolve_scope(test_db_session, None)
    selected = await resolve_scope(
        test_db_session, [*whole.datasets, *whole.maps, *whole.stories]
    )
    empty = {str(live.id), str(held.target_id)}
    for scope, expected in ((selected, set()), (whole, empty)):
        catalog = await read_catalog(test_db_session, scope)
        collections = Objects(catalog, uuid.uuid4(), Report()).collections()
        assert {c["id"] for c in collections if c["id"] in empty} == expected
        assert all(c["members"] == [] for c in collections if c["id"] in empty)


async def test_excluded_collection_members_do_not_use_the_catalog_budget(
    test_db_session, monkeypatch
):
    records = [Record(title="Member") for _ in range(128)]
    test_db_session.add_all(records)
    await test_db_session.flush()
    datasets = [Dataset(record_id=r.id, table_name=table_name()) for r in records]
    collections = [Collection(name=str(uuid.uuid4())) for _ in range(3)]
    test_db_session.add_all([*datasets, *collections])
    await test_db_session.flush()
    for i, collection in enumerate(collections):
        test_db_session.add_all(
            CollectionDataset(
                collection_id=collection.id, dataset_id=dataset.id, sort_order=-position
            )
            for position, dataset in enumerate(datasets[i:])
        )
    await test_db_session.flush()

    chosen = [datasets[-2].id, datasets[-1].id]
    scope = await resolve_scope(test_db_session, chosen)
    monkeypatch.setattr(pkg, "MAX_OBJECTS_BYTES", 10_000)
    catalog = await read_catalog(test_db_session, scope)
    report = Report()
    carried = Objects(catalog, uuid.uuid4(), report).collections()

    assert len(carried) == len(collections)
    for item in carried:
        assert item["members"] == [str(chosen[1]), str(chosen[0])]
    assert {
        e["id"]: e["count"] for e in report.entries if e["code"] == "members_left_out"
    } == {str(c.id): len(datasets) - i - len(chosen) for i, c in enumerate(collections)}


async def _child_rows(session, record_id, dataset_id, marker: str) -> None:
    for sql in (
        "INSERT INTO catalog.record_contacts (record_id, role, name, email) "
        "VALUES (:r, 'owner', :m, :m)",
        "INSERT INTO catalog.record_keywords (record_id, keyword, keyword_type) "
        "VALUES (:r, :m, 'theme')",
        "INSERT INTO catalog.record_translations (record_id, language, title, summary) "
        "VALUES (:r, 'fr', :m, :m)",
        "INSERT INTO catalog.record_distributions (record_id, distribution_type, "
        "format, url, title) VALUES (:r, 'download', 'csv', "
        "'https://example.org/' || :m, :m)",
        "INSERT INTO catalog.attribute_metadata (dataset_id, field_name, title, "
        "description) VALUES (:d, 'name', :m, :m)",
    ):
        await session.execute(text(sql), {"r": record_id, "d": dataset_id, "m": marker})


async def test_a_private_dataset_outside_the_selection_leaves_no_trace(
    world, test_db_session
):
    admin, made = world
    chosen = await vector_dataset(test_db_session, admin)
    hidden_marker = f"hidden{uuid.uuid4().hex[:8]}"
    hidden = await vector_dataset(
        test_db_session, admin, title=hidden_marker, values=f"'{hidden_marker}', g"
    )
    made["datasets"] += [chosen.id, hidden.id]
    chosen_id, hidden_id = chosen.id, hidden.id
    await _child_rows(test_db_session, hidden.record_id, hidden.id, hidden_marker)
    collection = (
        await test_db_session.execute(
            text(
                "INSERT INTO catalog.collections (name, description, created_by) "
                "VALUES ('Both', 'both', :a) RETURNING id"
            ),
            {"a": admin},
        )
    ).scalar_one()
    for dataset_id in (chosen_id, hidden_id):
        await test_db_session.execute(
            text(
                "INSERT INTO catalog.collection_datasets (collection_id, dataset_id) "
                "VALUES (:c, :d)"
            ),
            {"c": collection, "d": dataset_id},
        )
    await test_db_session.execute(
        text(
            "INSERT INTO catalog.dataset_relationships (source_dataset_id, "
            "target_dataset_id, source_column, label) VALUES (:s, :t, 'score', :m)"
        ),
        {"s": chosen.record_id, "t": hidden.record_id, "m": hidden_marker},
    )
    await test_db_session.commit()
    try:
        ids = await queue(test_db_session, admin, [chosen_id])
        await run(ids)

        assert (await state(test_db_session, ids[0])).status == "ready"
        files = await read_package(test_db_session, ids[0])
        _manifest, objects = check(files)
        assert hidden_marker.encode() not in every_byte(files)
        assert str(hidden_id).encode() not in every_byte(files)
        [carried] = objects["objects/collections.json"].collections
        assert carried.members == [chosen_id]
        assert objects["objects/relationships.json"].relationships == []
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text("DELETE FROM catalog.collections WHERE id = :c"), {"c": collection}
        )
        await test_db_session.commit()


async def test_a_story_alone_brings_its_maps_terrain_and_mosaic_members(
    world, test_db_session
):
    admin, made = world
    layer_data = await vector_dataset(test_db_session, admin)
    member = await create_raster_dataset(test_db_session, created_by=admin)
    mosaic = await create_raster_dataset(
        test_db_session, created_by=admin, record_type="vrt_dataset"
    )
    dem = await create_raster_dataset(test_db_session, created_by=admin)
    made["datasets"] += [layer_data.id, member.id, mosaic.id, dem.id]
    await test_db_session.execute(
        text(
            "INSERT INTO catalog.vrt_source_links (vrt_dataset_id, source_dataset_id) "
            "VALUES (:v, :m)"
        ),
        {"v": mosaic.id, "m": member.id},
    )
    map_ = Map(
        name="Closure",
        created_by=admin,
        terrain_config={"source_dataset_id": str(dem.id)},
    )
    test_db_session.add(map_)
    await test_db_session.flush()
    for index, dataset in enumerate((layer_data, mosaic)):
        test_db_session.add(
            MapLayer(
                map_id=map_.id,
                dataset_id=dataset.id,
                sort_order=index,
                paint={},
                layout={},
            )
        )
    story = Story(
        title="Closure",
        created_by=admin,
        draft={"chapters": [{"scene": {"map_id": str(map_.id)}}]},
    )
    test_db_session.add(story)
    await test_db_session.commit()
    made["maps"].append(map_.id)
    made["stories"].append(story.id)

    scope = await resolve_scope(test_db_session, [story.id])

    assert scope.maps == {map_.id}
    assert scope.datasets == {layer_data.id, mosaic.id, member.id, dem.id}
    assert scope.stories == {story.id}

    alone = await resolve_scope(test_db_session, [mosaic.id])
    assert alone.datasets == {mosaic.id, member.id}


async def test_a_left_out_terrain_source_is_named_by_its_dataset_id(
    world, test_db_session, monkeypatch
):
    admin, made = world
    shown = await vector_dataset(test_db_session, admin)
    dem = await vector_dataset(test_db_session, admin)
    made["datasets"] += [shown.id, dem.id]
    dem_id, dem_record = dem.id, dem.record_id
    map_ = Map(
        name="Terrain",
        created_by=admin,
        terrain_config={"source_dataset_id": str(dem_id)},
    )
    test_db_session.add(map_)
    await test_db_session.flush()
    test_db_session.add(
        MapLayer(map_id=map_.id, dataset_id=shown.id, sort_order=0, paint={}, layout={})
    )
    await test_db_session.commit()
    made["maps"].append(map_.id)
    map_id = map_.id
    real = export_jobs.resolve_scope

    async def without_the_dem(session, selection):
        scope = await real(session, selection)
        return Scope(scope.datasets - {dem_id}, scope.maps, scope.stories)

    monkeypatch.setattr(export_jobs, "resolve_scope", without_the_dem)
    ids = await queue(test_db_session, admin, [map_id])

    await run(ids)

    assert (await state(test_db_session, ids[0])).status == "ready"
    files = await read_package(test_db_session, ids[0])
    manifest, objects = check(files)
    report = objects["report.json"]
    assert dem_id in pkg.left_out_ids(report)
    entry = next(e for e in report.entries if e.id == dem_id)
    entry.id = dem_record
    assert check_package(manifest, objects, left_out=pkg.left_out_ids(report)) != []


async def test_addresses_and_omitted_columns_never_leave(
    world, test_db_session, monkeypatch, caplog
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    made["datasets"].append(dataset.id)
    dataset_id = dataset.id
    await test_db_session.execute(
        update(Dataset)
        .where(Dataset.id == dataset_id)
        .values(
            source_url=f"https://u:{SECRET}@data.example/rest/0?f=json&token={SECRET}",
            origin_ref={
                "kind": "service",
                "service_url": f"https://data.example/wfs?service=WFS&ticket={SECRET}",
            },
            # Columns the package doesn't carry.
            column_info=[{"name": SECRET}],
            sample_values={"name": [SECRET]},
            quality_detail={"note": SECRET},
            source_health_detail=SECRET,
            quicklook_256_uri=f"quicklooks/{SECRET}.png",
            origin_uri=f"service://{SECRET}",
        )
    )
    await test_db_session.execute(
        text(
            "INSERT INTO catalog.record_distributions (record_id, distribution_type, "
            "format, url) VALUES (:r, 'api', 'json', :u)"
        ),
        {"r": dataset.record_id, "u": f"https://api.example/q?apikey={SECRET}"},
    )
    map_ = Map(
        name="Addresses",
        created_by=admin,
        basemap_style="keyed",
        bookmarks=[{"name": "b", "link": f"https://u:{SECRET}@example.org/"}],
    )
    test_db_session.add(map_)
    await test_db_session.flush()
    test_db_session.add(
        MapLayer(
            map_id=map_.id,
            dataset_id=dataset_id,
            sort_order=0,
            paint={},
            layout={},
            popup_config={"link": f"https://example.org/?access_token={SECRET}"},
        )
    )
    await test_db_session.commit()
    made["maps"].append(map_.id)
    map_id = map_.id

    async def basemaps(_db):
        return [
            {
                "id": "keyed",
                "label": "Keyed",
                "url": f"https://tiles.example/s?key={SECRET}",
            }
        ]

    monkeypatch.setattr(BASEMAPS, "get_uncached", basemaps)
    caplog.set_level(logging.DEBUG)
    ids = await queue(test_db_session, admin, [map_id])

    await run(ids)

    assert (await state(test_db_session, ids[0])).status == "ready"
    files = await read_package(test_db_session, ids[0])
    _manifest, objects = check(files)
    assert SECRET.encode() not in every_byte(files)
    assert SECRET not in caplog.text
    details = await test_db_session.scalars(
        select(AuditLog.details).where(AuditLog.resource_id == str(ids[0]))
    )
    assert SECRET not in json.dumps(list(details), default=str)
    shortened = {
        (e.kind, e.field)
        for e in objects["report.json"].entries
        if e.code == "address_shortened"
    }
    assert ("dataset", "/origin/source_url") in shortened
    assert ("map", "/basemap/entry/url") in shortened
    obj = objects[f"objects/datasets/{dataset_id}.json"]
    assert obj.origin.ref["service_url"] == "https://data.example/wfs"


async def test_a_second_trip_carries_lineage_authorship_and_intended_sharing(
    world, test_db_session
):
    admin, made = world
    dataset = await vector_dataset(test_db_session, admin)
    other = await create_dataset(test_db_session, created_by=admin)
    made["datasets"].extend([dataset.id, other.id])
    dataset_id = dataset.id
    record = await test_db_session.get(Record, dataset.record_id)
    earlier = {"instance_id": str(uuid.uuid4()), "id": str(uuid.uuid4())}
    held_id = uuid.uuid4()
    import_id = (
        await test_db_session.execute(
            text(
                "INSERT INTO catalog.workspace_imports (package_digest, format_version, "
                "status) VALUES (:d, '1.0', 'complete') RETURNING id"
            ),
            {"d": "0" * 64},
        )
    ).scalar_one()
    items = [
        (
            "dataset",
            dataset_id,
            "done",
            {
                "visibility": "public",
                "record_status": "published",
                "groups": [],
                "roles": [],
            },
            {"updated_at": record.updated_at.isoformat()},
        ),
        (
            "collection",
            held_id,
            "held",
            {
                "description": "kept",
                "owner": str(admin),
                "datasets": [str(other.id), str(dataset_id)],
            },
            None,
        ),
    ]
    for kind, target, status, intended, stamp in items:
        await test_db_session.execute(
            text(
                "INSERT INTO catalog.workspace_import_items (import_id, kind, source_id, "
                "target_id, status, name, intended, lineage, authorship, target_stamp) "
                "VALUES (:i, :k, :s, :t, :st, 'Held', CAST(:it AS jsonb), "
                "CAST(:l AS jsonb), CAST(:a AS jsonb), CAST(:ts AS jsonb))"
            ),
            {
                "i": import_id,
                "k": kind,
                "s": uuid.uuid4(),
                "t": target,
                "st": status,
                "it": json.dumps(intended),
                "l": json.dumps({"entries": [earlier]}),
                "a": json.dumps({"created_by": "someone@source", "created_at": None}),
                "ts": None if stamp is None else json.dumps(stamp),
            },
        )
    await test_db_session.commit()
    try:
        ids = await queue(test_db_session, admin, [dataset_id])
        await run(ids)
        _m, objects = check(await read_package(test_db_session, ids[0]))
        obj = objects[f"objects/datasets/{dataset_id}.json"]
        assert [str(e.id) for e in obj.lineage][0] == earlier["id"]
        assert len(obj.lineage) == 2
        assert obj.authorship.created_by == "someone@source"
        assert obj.intended.visibility == "public"
        [held] = objects["objects/collections.json"].collections
        assert (held.id, held.members, held.description) == (
            held_id,
            [dataset_id],
            "kept",
        )
        [omitted] = [
            e for e in objects["report.json"].entries if e.code == "members_left_out"
        ]
        assert (omitted.id, omitted.count) == (held_id, 1)
        assert str(other.id) not in objects["report.json"].model_dump_json()

        await test_db_session.execute(
            update(Record)
            .where(Record.id == obj.record_id)
            .values(visibility="internal", updated_at=text("now()"))
        )
        await test_db_session.commit()
        again = await queue(test_db_session, admin, [dataset_id])
        await run(again)
        _m, objects = check(await read_package(test_db_session, again[0]))
        changed = objects[f"objects/datasets/{dataset_id}.json"]
        assert changed.intended.visibility == "internal"
        assert changed.authorship.created_by == "someone@source"

        # Private again, but edited since the import: that is a decision too.
        await test_db_session.execute(
            update(Record)
            .where(Record.id == obj.record_id)
            .values(visibility="private", updated_at=text("now()"))
        )
        await test_db_session.commit()
        third = await queue(test_db_session, admin, [dataset_id])
        await run(third)
        _m, objects = check(await read_package(test_db_session, third[0]))
        assert objects[f"objects/datasets/{dataset_id}.json"].intended.visibility == (
            "private"
        )
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text("DELETE FROM catalog.workspace_imports WHERE id = :i"),
            {"i": import_id},
        )
        await test_db_session.commit()


async def _related(session, admin, made, *, child_column: str):
    parent = await vector_dataset(session, admin, rows=5, title="Parent")
    child = await vector_dataset(
        session,
        admin,
        rows=6,
        title="Child",
        columns=f"name text, parent_gid {child_column}",
        values="'c' || g, CASE WHEN g = 6 THEN NULL WHEN g = 5 THEN 99 ELSE g END",
    )
    made["datasets"] += [parent.id, child.id]
    label = f"rel-{uuid.uuid4().hex[:8]}"
    await session.execute(
        text(
            "INSERT INTO catalog.dataset_relationships (source_dataset_id, "
            "target_dataset_id, source_column, target_column, label) "
            "VALUES (:s, :t, 'parent_gid', 'gid', :l)"
        ),
        {"s": child.record_id, "t": parent.record_id, "l": label},
    )
    await session.commit()
    return parent.id, child.id, parent.table_name, label


async def _unrelate(session, label: str) -> None:
    await session.rollback()
    await session.execute(
        text("DELETE FROM catalog.dataset_relationships WHERE label = :l"), {"l": label}
    )
    await session.commit()


async def test_a_relationship_carries_its_counts_and_lineage(world, test_db_session):
    admin, made = world
    parent, child, _table, label = await _related(
        test_db_session, admin, made, child_column="integer"
    )
    rel_id = await test_db_session.scalar(
        text("SELECT id FROM catalog.dataset_relationships WHERE label = :l"),
        {"l": label},
    )
    earlier = {"instance_id": str(uuid.uuid4()), "id": str(uuid.uuid4())}
    import_id = await test_db_session.scalar(
        text(
            "INSERT INTO catalog.workspace_imports (package_digest, format_version, "
            "status) VALUES (:d, '1.0', 'complete') RETURNING id"
        ),
        {"d": "1" * 64},
    )
    await test_db_session.execute(
        text(
            "INSERT INTO catalog.workspace_import_items (import_id, kind, source_id, "
            "target_id, status, name, lineage) VALUES (:i, 'relationship', :s, :t, "
            "'done', 'Rel', CAST(:l AS jsonb))"
        ),
        {
            "i": import_id,
            "s": uuid.uuid4(),
            "t": rel_id,
            "l": json.dumps({"entries": [earlier]}),
        },
    )
    await test_db_session.commit()
    try:
        ids = await queue(test_db_session, admin, [parent, child])
        await run(ids)
        assert (await state(test_db_session, ids[0])).status == "ready"
        _m, objects = check(await read_package(test_db_session, ids[0]))
        [rel] = objects["objects/relationships.json"].relationships
        # Four children have a parent, one names a missing one, a null is neither.
        assert (rel.matched, rel.unmatched) == (4, 1)
        assert [str(e.id) for e in rel.lineage] == [earlier["id"], str(rel_id)]
    finally:
        await _unrelate(test_db_session, label)
        await test_db_session.execute(
            text("DELETE FROM catalog.workspace_imports WHERE id = :i"),
            {"i": import_id},
        )
        await test_db_session.commit()


async def test_columns_that_dont_compare_make_a_broken_relationship(
    world, test_db_session
):
    admin, made = world
    parent, child, _table, label = await _related(
        test_db_session, admin, made, child_column="text"
    )
    try:
        ids = await queue(test_db_session, admin, [parent, child])
        await run(ids)
        assert (await state(test_db_session, ids[0])).status == "ready"
        _m, objects = check(await read_package(test_db_session, ids[0]))
        codes = [e.code for e in objects["report.json"].entries]
        assert "relationship_broken" in codes
    finally:
        await _unrelate(test_db_session, label)


async def test_a_changed_target_names_the_target(world, test_db_session, monkeypatch):
    from app.modules.workspace.export_snapshot import TableChanged

    admin, made = world
    parent, child, _table, label = await _related(
        test_db_session, admin, made, child_column="integer"
    )

    async def target_changed(_snapshot, _checker, _source, target):
        raise TableChanged(oid=target.oid)

    monkeypatch.setattr(export_jobs, "relationship_counts", target_changed)
    try:
        ids = await queue(test_db_session, admin, [parent, child])
        await run(ids)
        export = await state(test_db_session, ids[0])
        assert export.error_code == "table_changed"
        assert "Parent" in export.error_message
    finally:
        await _unrelate(test_db_session, label)


@pytest.mark.parametrize(
    "value",
    [f" https://u:{SECRET}@maps.example/x", f"s3://key:{SECRET}@bucket/data.tif"],
)
def test_user_info_goes_from_any_address(value):
    from app.modules.workspace.export_catalog import Report, _Addresses

    report = Report()
    addresses = _Addresses(report, "dataset", None, "D")

    assert SECRET not in addresses.service(value, "/a")
    assert SECRET not in addresses.authored_in({"link": value}, "/b")["link"]
    assert [e["code"] for e in report.entries] == ["address_shortened"] * 2


@pytest.mark.parametrize("left_out", ["source", "join"])
async def test_provenance_naming_a_left_out_dataset_leaves_no_trace(
    world, test_db_session, left_out
):
    admin, made = world
    chosen = await vector_dataset(test_db_session, admin, title="Chosen")
    source = await vector_dataset(test_db_session, admin, title="Source")
    joined = await vector_dataset(test_db_session, admin, title="Joined")
    made["datasets"] += [chosen.id, source.id, joined.id]
    marker = f"joincol{uuid.uuid4().hex[:8]}"
    summary = f"Joined {marker} from Source and Joined."
    await test_db_session.execute(
        update(Record)
        .where(Record.id == chosen.record_id)
        .values(
            lineage_summary=summary,
            derived_from={
                "dataset_id": str(source.id),
                "operation": "join",
                "params": {
                    "join_dataset_id": str(joined.id),
                    "join_fields": [marker],
                    "join_filter": {"op": "=", "args": [marker, 1]},
                    "how": "left",
                },
            },
        )
    )
    await test_db_session.commit()
    chosen_id, source_id, joined_id = chosen.id, source.id, joined.id
    selection = [chosen_id] if left_out == "source" else [chosen_id, source_id]

    ids = await queue(test_db_session, admin, selection)
    await run(ids)

    assert (await state(test_db_session, ids[0])).status == "ready"
    files = await read_package(test_db_session, ids[0])
    _m, objects = check(files)
    data = every_byte(files)
    assert str(joined_id).encode() not in data
    assert marker.encode() not in data
    obj = objects[f"objects/datasets/{chosen_id}.json"]
    assert obj.record.lineage_summary == REDACTED_SUMMARY
    if left_out == "source":
        assert str(source_id).encode() not in data
        assert obj.record.derived_from is None
    else:
        assert obj.record.derived_from == {
            "dataset_id": str(source_id),
            "operation": "join",
            "params": {"how": "left"},
        }
    lines = [
        (e.id, e.code, e.field)
        for e in objects["report.json"].entries
        if e.code == "derived_from_left_out"
    ]
    assert lines == [(chosen_id, "derived_from_left_out", "derived_from")]


async def test_provenance_inside_the_package_is_kept_whole(world, test_db_session):
    admin, made = world
    chosen = await vector_dataset(test_db_session, admin)
    source = await vector_dataset(test_db_session, admin)
    made["datasets"] += [chosen.id, source.id]
    derived = {
        "dataset_id": str(source.id),
        "operation": "buffer",
        "params": {"mask_dataset_id": str(source.id), "mask_filter": {"x": 1}},
    }
    await test_db_session.execute(
        update(Record)
        .where(Record.id == chosen.record_id)
        .values(lineage_summary="Buffered.", derived_from=derived)
    )
    await test_db_session.commit()
    chosen_id = chosen.id

    ids = await queue(test_db_session, admin, [chosen_id, source.id])
    await run(ids)

    _m, objects = check(await read_package(test_db_session, ids[0]))
    record = objects[f"objects/datasets/{chosen_id}.json"].record
    assert (record.derived_from, record.lineage_summary) == (derived, "Buffered.")


async def test_a_database_error_while_counting_fails_the_export(
    world, test_db_session, monkeypatch
):
    from app.modules.workspace import export_tables

    admin, made = world
    parent, child, _table, label = await _related(
        test_db_session, admin, made, child_column="text"
    )
    # As if the statement were cancelled rather than the types not comparing.
    monkeypatch.setattr(export_tables, "sqlstate", lambda exc: "57014")
    try:
        ids = await queue(test_db_session, admin, [parent, child])
        await run(ids)
        export = await state(test_db_session, ids[0])
        assert (export.status, export.error_code) == ("failed", "export_failed")
    finally:
        await _unrelate(test_db_session, label)
