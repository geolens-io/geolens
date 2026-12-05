"""A GeoJSON file whose declared CRS GDAL can't resolve is an unknown CRS,
not WGS 84.

GDAL falls back to WGS 84, without saying so, for a ``link`` or ``url`` CRS
it may not fetch, a name it doesn't know and a ``crs`` member of the wrong
shape. The file is scanned for what it declares instead, and only a listed
spelling of WGS 84 is taken as WGS 84. Three layers here: the scan on its own,
the scan against what a real GDAL reads from the same bytes (so a GDAL upgrade
that changes either side fails), and the preview and import doors.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Request
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core.config import settings
from app.core.upload_errors import UnsafeUploadError
from app.modules.auth.models import User
from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.jobs.models import IngestJob
from app.processing.ingest import geojson_crs, ogr
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import apply_manifest
from app.processing.ingest.tasks import (
    ingest_file,
    ingest_manifest_v2_file,
    reupload_file,
)
from app.core.missing_crs import check_missing_crs
from app.processing.ingest.tasks_reupload import _detect_reupload_crs
from tests.factories import create_dataset, get_user_id
from tests.test_admin_dataset_list_after_publish import (  # noqa: F401 -- fixtures
    job_ids,
    store,
)
from tests.test_url_import_async_1710 import (
    _accept_any_url,
    _capture_defer,
    _install_body,
    _run_task,
)

needs_gdal = pytest.mark.skipif(
    shutil.which("ogr2ogr") is None or shutil.which("ogrinfo") is None,
    reason="needs the GDAL command line",
)

# Central London in British National Grid. Read as degrees it is nowhere.
_EASTING, _NORTHING = 530000, 180000
_NAME = '{"type":"name","properties":{"name":"urn:ogc:def:crs:EPSG::27700"}}'
# What GDAL writes for a WGS 84 layer. The scan answers for what a file
# declares, so this is its "nothing to resolve" twin of the two above.
_CRS84 = '{"type":"name","properties":{"name":"urn:ogc:def:crs:OGC:1.3:CRS84"}}'
_LINK = (
    '{"type":"link","properties":'
    '{"href":"http://crs.example.test/27700.wkt","type":"ogcwkt"}}'
)
_FEATURE = (
    '{"type":"Feature","properties":{"name":"a"},'
    '"geometry":{"type":"Point","coordinates":[%d,%d]}}' % (_EASTING, _NORTHING)
)


def _collection(before: str = "", after: str = "", feature: str = _FEATURE) -> bytes:
    return (
        '{"type":"FeatureCollection",%s"features":[%s]%s}' % (before, feature, after)
    ).encode()


def _named_collection(crs: str) -> bytes:
    """A document whose ``roads`` member is the collection GDAL reads as the
    layer, with its own ``crs``."""
    return (
        '{"roads":{"type":"FeatureCollection","crs":%s,"features":[%s]}}'
        % (crs, _FEATURE)
    ).encode()


# Where GDAL reads a layer's CRS from: a root member named ``crs``, however
# the name is cased, escaped or quoted, and wherever it sits.
_READ_PLACEMENTS = {
    "before-features": lambda crs: _collection(before=f'"crs":{crs},'),
    "after-features": lambda crs: _collection(after=f',"crs":{crs}'),
    "upper-case-name": lambda crs: _collection(before=f'"CRS":{crs},'),
    "escaped-name": lambda crs: _collection(before=f'"c\\u0072s":{crs},'),
    # GDAL takes single quotes only from a document that opens with them.
    "single-quoted-names": lambda crs: (
        "{'type':'FeatureCollection','crs':%s,'features':[%s]}" % (crs, _FEATURE)
    ).encode(),
    "upper-case-type": lambda crs: _collection(
        before='"crs":%s,' % crs.replace('"type"', '"TYPE"', 1)
    ),
    "feature-root": lambda crs: _FEATURE.replace(
        '"properties"', f'"crs":{crs},"properties"'
    ).encode(),
    # GDAL holds a name as a C string, so it ends at an escaped NUL.
    "name-ending-at-a-nul": lambda crs: _collection(before=f'"crs\\u0000x":{crs},'),
    "type-ending-at-a-nul": lambda crs: _collection(
        before='"crs":%s,' % crs.replace('"type"', '"type\\u0000x"', 1)
    ),
    "jsonp-wrapper": lambda crs: b"jsonp(%s)" % _collection(before=f'"crs":{crs},'),
    "loadGeoJSON-wrapper": lambda crs: (
        b"\xef\xbb\xbfloadGeoJSON(%s)" % _collection(after=f',"crs":{crs}')
    ),
}
# GDAL skips a comment in a document with a Feature at its root. The quote in
# this one would put the scan inside a string, so the scan stops at the slash.
_COMMENTED = _FEATURE.replace('"properties"', '/* " */"crs":%s,/* " */"properties"')
# Comments GDAL skips between the member's name and its value.
_COMMENT_FORMS = {
    "before-the-name": _COMMENTED,
    "after-the-name": _FEATURE.replace('"properties"', '"crs"/* c */:%s,"properties"'),
    "around-the-colon": _FEATURE.replace(
        '"properties"', '"crs" /* c */ : /* c */ %s,"properties"'
    ),
    "before-the-value": _FEATURE.replace(
        '"properties"', '"crs":/* c */%s,"properties"'
    ),
    "line-after-the-name": _FEATURE.replace(
        '"properties"', '"crs"// c\n:%s,"properties"'
    ),
    "line-before-the-value": _FEATURE.replace(
        '"properties"', '"crs":// c\n%s,"properties"'
    ),
}
# Members of the same name that are not the layer's CRS.
_UNREAD_PLACEMENTS = {
    "in-a-feature": lambda crs: _collection(
        feature=_FEATURE.replace('"properties"', f'"crs":{crs},"properties"')
    ),
    "in-a-geometry": lambda crs: _collection(
        feature=_FEATURE.replace('"coordinates"', f'"crs":{crs},"coordinates"')
    ),
    "in-properties": lambda crs: _collection(
        feature=_FEATURE.replace('"name":"a"', f'"name":"a","crs":{crs}')
    ),
}
# A repeated name keeps its last value; of two spellings the first is read.
# Each entry: the document for a name twin, and whether the link is the CRS
# GDAL uses.
_REPEATED = {
    "name-then-link": lambda name: (f'"crs":{name},"crs":{_LINK},', True),
    "link-then-name": lambda name: (f'"crs":{_LINK},"crs":{name},', False),
    "name-then-LINK": lambda name: (f'"crs":{name},"CRS":{_LINK},', False),
    "LINK-then-name": lambda name: (f'"CRS":{_LINK},"crs":{name},', True),
}


def _repeated(case: str, name: str) -> tuple[bytes, bool]:
    before, link_is_used = _REPEATED[case](name)
    return _collection(before=before), link_is_used


def _name(value: str) -> str:
    return '{"type":"name","properties":{"name":%s}}' % json.dumps(value)


# Name spellings of an EPSG code that GDAL resolves; @ stands for the code.
_EPSG_NAMES = [
    "EPSG:@",
    "epsg:@",
    " EPSG:@ ",
    "\tEPSG:@\r\n",
    "EPSG: @",
    "EPSGA:@",
    "urn:ogc:def:crs:EPSG::@",
    "urn:ogc:def:crs:EPSG:6.6:@",
    "URN:OGC:DEF:CRS:EPSG::@",
    "urn:ogc:def:crs:EPSG:@",
    "urn:x-ogc:def:crs:EPSG:@",
    "urn:x-ogc:def:crs:EPSG::@",
    "urn:x-ogc:def:crs:EPSG:6.11:@",
    "urn:opengis:def:crs:EPSG::@",
    "urn:opengis:crs:EPSG::@",
    "http://www.opengis.net/def/crs/EPSG/0/@",
    "https://www.opengis.net/def/crs/EPSG/0/@",
    "http://www.opengis.net/def/crs/EPSG/0/@/",
    "https://opengis.net/def/crs/EPSG/9.8/@/",
    "http://www.opengis.net/def/crs/EPSG/9.8/@",
    "http://opengis.net/def/crs/EPSG/0/@",
    "http://www.opengis.net/def/crs/epsg/0/@",
]
# Every declaration of an EPSG code that GDAL resolves, by any CRS type.
_EPSG_DECLARATIONS = [
    *(_name(spelling) for spelling in _EPSG_NAMES),
    '{"type":"Name","properties":{"name":"EPSG:@"}}',
    '{"type":"named","properties":{"name":"EPSG:@"}}',
    '{"type":"name","Properties":{"NAME":"EPSG:@"}}',
    '{"type":"name","properties":{"name":"EPSG:27700","name":"EPSG:@"}}',
    '{"type":"name","properties":{"name":"EPSG:@\\u0000tail"}}',
    '{"type":"EPSG","properties":{"code":@}}',
    '{"type":"EPSG","properties":{"code":"@"}}',
    '{"type":"EPSG","properties":{"code":" \\t@\\r\\n"}}',
    '{"type":"EPSG","properties":{"code":@.0}}',
    '{"type":"epsg","properties":{"CODE":@}}',
    '{"type":"OGC","properties":{"urn":"urn:ogc:def:crs:EPSG::@"}}',
    '{"type":"ogc","properties":{"urn":"urn:ogc:def:crs:EPSG::@"}}',
]
# Other declarations of WGS 84 the scan accepts, with GDAL's answer for each:
# 4326 where it resolves the name to EPSG:4326 or falls back, None where it
# resolves OGC:CRS84, which has no EPSG code and imports as 4326.
_WGS84_DECLARATIONS = {
    _name("urn:ogc:def:crs:OGC:1.3:CRS84"): 4326,
    _name("URN:OGC:DEF:CRS:OGC:1.3:CRS84"): 4326,
    _name("urn:ogc:def:crs:OGC::CRS84"): None,
    _name("urn:ogc:def:crs:OGC:CRS84"): None,
    _name("urn:x-ogc:def:crs:OGC:CRS84"): None,
    _name("urn:ogc:def:crs:OGC:CRS84h"): None,
    _name("urn:x-ogc:def:crs:OGC:1.3:CRS84"): None,
    _name("OGC:CRS84"): None,
    _name("ogc:crs84"): None,
    _name("CRS:84"): None,
    _name("http://www.opengis.net/def/crs/OGC/1.3/CRS84"): None,
    _name("https://www.opengis.net/def/crs/OGC/1.3/CRS84"): None,
    _name("http://www.opengis.net/def/crs/OGC/0/CRS84"): None,
    _name("urn:ogc:def:crs:OGC::CRS84h"): None,
    _name("OGC:CRS84h"): None,
    _name("http://www.opengis.net/def/crs/OGC/0/CRS84h"): None,
    _name("http://www.opengis.net/def/crs/OGC/1.3/CRS84/"): None,
    _name("https://www.opengis.net/def/crs/OGC/0/CRS84h/"): None,
    _name("WGS84"): 4326,
    _name("wgs84"): 4326,
    '{"type":"OGC","properties":{"urn":"urn:ogc:def:crs:OGC:1.3:CRS84"}}': None,
    # Spellings GDAL doesn't resolve. Its fallback is what they mean.
    _name("CRS84"): 4326,
    _name("WGS 84"): 4326,
    _name("HTTP://WWW.OPENGIS.NET/DEF/CRS/EPSG/0/4326"): 4326,
    '"EPSG:4326"': 4326,
}
# Declarations GDAL can't use, with its answer for each: WGS 84, or no EPSG
# code where it resolved a CRS that has none.
_UNRESOLVED_DECLARATIONS = {
    "name-not-a-code": (_name("NAD83 / UTM zone 18N"), 4326),
    "unknown-epsg-code": (_name("urn:ogc:def:crs:EPSG::999999"), 4326),
    "other-http-url": (_name("http://crs.example.test/27700"), 4326),
    "name-without-properties": ('{"type":"name"}', 4326),
    "epsg-type-unknown-code": ('{"type":"EPSG","properties":{"code":999999}}', 4326),
    "proj4-type": (
        '{"type":"proj4","properties":{"proj4":"+proj=utm +zone=18 +datum=NAD83"}}',
        4326,
    ),
    "crs-as-a-string": ('"EPSG:27700"', 4326),
    "esri-code": (_name("ESRI:102100"), None),
    "proj-string": (_name("+proj=utm +zone=18 +datum=NAD83"), None),
    "nad83-as-crs83": (_name("urn:ogc:def:crs:OGC:1.3:CRS83"), None),
    "not-quite-a-code": (_name("urn:ogc:def:crs:EPSG:14326"), 4326),
    "code-with-a-tail": (_name("EPSG:43260"), 4326),
    "empty-object": ("{}", 4326),
    "a-number": ("27700", 4326),
    "an-array": ('["EPSG:4326"]', 4326),
}
# Near spellings of WGS 84 the scan refuses, with GDAL's answer for each. A
# version is digit groups joined by single dots, and a URL takes one slash at
# its end, no more.
_WGS84_LOOKALIKES = {
    _name("http://www.opengis.net/def/crs/EPSG/../4326"): 4326,
    _name("http://www.opengis.net/def/crs/EPSG/./4979"): 4979,
    _name("http://www.opengis.net/def/crs/EPSG/0./4326"): 4326,
    _name("http://www.opengis.net/def/crs/EPSG/0..0/4326"): 4326,
    _name("http://www.opengis.net/def/crs/EPSG/../4326/"): 4326,
    _name("http://www.opengis.net/def/crs/EPSG/0/4326//"): 4326,
    _name("http://www.opengis.net/def/crs/OGC/../CRS84"): None,
    _name("http://www.opengis.net/def/crs/OGC/./CRS84h"): None,
    _name("http://www.opengis.net/def/crs/OGC/1.3/CRS84//"): None,
    _name("urn:ogc:def:crs:EPSG:.:4326"): 4326,
    _name("urn:ogc:def:crs:EPSG:..:4979"): 4979,
    _name("urn:ogc:def:crs:EPSG:.6:4326"): 4326,
    _name("urn:ogc:def:crs:EPSG:6..6:4326"): 4326,
    _name("urn:x-ogc:def:crs:EPSG:..:4326"): 4326,
    _name("urn:opengis:crs:EPSG:.:4326"): 4326,
    _name("urn:opengis:def:crs:EPSG:..:4326"): 4326,
    _name("urn:ogc:def:crs:OGC:.:CRS84"): None,
    _name("urn:ogc:def:crs:OGC:..:CRS84h"): None,
    _name("urn:ogc:def:crs:OGC:1.:CRS84"): None,
    _name("urn:x-ogc:def:crs:OGC:..:CRS84"): None,
    _name("OGC:.:CRS84"): 4326,
    '"http://www.opengis.net/def/crs/EPSG/../4326"': 4326,
    '"urn:ogc:def:crs:OGC:.:CRS84"': 4326,
}


def _scan(document: bytes) -> bool:
    size = geojson_crs._CHUNK_BYTES
    return geojson_crs._declares_other(
        lambda: (document[at : at + size] for at in range(0, len(document), size)),
        math.inf,
    )


def _declares(path: Path) -> bool:
    return geojson_crs.declares_other_crs(str(path), math.inf)


@pytest.fixture(params=[1024 * 1024, 7, 1], ids=["whole", "7-byte", "1-byte"])
def chunk_bytes(request, monkeypatch) -> int:
    """Read sizes that put every token boundary on a chunk boundary."""
    monkeypatch.setattr(geojson_crs, "_CHUNK_BYTES", request.param)
    return request.param


class TestTheScan:
    @pytest.mark.parametrize("placement", _READ_PLACEMENTS)
    def test_a_root_link_crs_is_found(self, placement, chunk_bytes):
        assert _scan(_READ_PLACEMENTS[placement](_LINK)) is True
        assert _scan(_READ_PLACEMENTS[placement](_NAME)) is True
        assert _scan(_READ_PLACEMENTS[placement](_CRS84)) is False

    @pytest.mark.parametrize("placement", _UNREAD_PLACEMENTS)
    def test_a_nested_member_of_the_same_name_is_not_the_crs(
        self, placement, chunk_bytes
    ):
        assert _scan(_UNREAD_PLACEMENTS[placement](_LINK)) is False
        assert _scan(_UNREAD_PLACEMENTS[placement](_NAME)) is False

    @pytest.mark.parametrize("case", _REPEATED)
    def test_a_repeated_member_resolves_as_gdal_resolves_it(self, case, chunk_bytes):
        document, link_is_used = _repeated(case, _CRS84)
        assert _scan(document) is link_is_used

    @pytest.mark.parametrize(
        "crs",
        [
            '{"type":"link"}',
            '{"type":"LINK","properties":{"href":"x"}}',
            '{"type":"url","properties":{"url":"http://crs.example.test/"}}',
            '{"type":"Url"}',
            # GDAL matches the type by prefix.
            '{"type":"linked"}',
            # A link is not read for a name, whatever its properties say.
            '{"type":"link","properties":{"name":"EPSG:4326","href":"EPSG:4326"}}',
        ],
    )
    def test_a_link_or_url_type_declares_another_crs(self, crs, chunk_bytes):
        assert _scan(_collection(before=f'"crs":{crs},')) is True

    @pytest.mark.parametrize("code", ["4326", "4979"])
    @pytest.mark.parametrize("declaration", _EPSG_DECLARATIONS)
    def test_wgs84_by_its_epsg_code_declares_no_other_crs(
        self, declaration, code, chunk_bytes
    ):
        crs = declaration.replace("@", code)
        assert _scan(_collection(before=f'"crs":{crs},')) is False

    @pytest.mark.parametrize(
        "code", ["27700", "3857", "4269", "999999", "43260", "432"]
    )
    @pytest.mark.parametrize("declaration", _EPSG_DECLARATIONS)
    def test_any_other_epsg_code_declares_another_crs(self, declaration, code):
        crs = declaration.replace("@", code)
        assert _scan(_collection(before=f'"crs":{crs},')) is True

    @pytest.mark.parametrize("crs", _WGS84_DECLARATIONS)
    def test_wgs84_by_another_name_declares_no_other_crs(self, crs, chunk_bytes):
        assert _scan(_collection(before=f'"crs":{crs},')) is False

    @pytest.mark.parametrize("case", _UNRESOLVED_DECLARATIONS)
    def test_a_declaration_gdal_cannot_use_declares_another_crs(
        self, case, chunk_bytes
    ):
        crs = _UNRESOLVED_DECLARATIONS[case][0]
        assert _scan(_collection(before=f'"crs":{crs},')) is True
        assert _scan(_collection(after=f',"crs":{crs}')) is True

    @pytest.mark.parametrize(
        "crs",
        [
            _name(""),
            _name("WGS_1984"),
            _name("EPSG:4326+5773"),
            _name("+proj=longlat +datum=WGS84 +no_defs"),
            _name("EPSG::4326"),
            _name("4326"),
            _name("urn:ogc:def:crs:EPSG::4326,extra"),
            # GDAL takes any text as the version. The list takes a number.
            _name("urn:ogc:def:crs:EPSG:x:4326"),
            _name("urn:ogc:def:crs:OGC:x:CRS84"),
            # A no-break space is not space to GDAL.
            _name("\u00a0EPSG:4326"),
            _name("EPSG:4326\u00a0"),
            _name("EPSG:\u00a04326"),
            '{"type":"EPSG","properties":{"code":"\u00a04326"}}',
            '{"type":"EPSG","properties":{"code":"4326\u00a0"}}',
            '{"type":"OGC","properties":{"urn":"\u00a0urn:ogc:def:crs:EPSG::4326"}}',
            _name("xEPSG:4326"),
            _name("EPSG:4326x"),
            _name("EPSG:4326\n27700"),
            '{"type":"name","properties":{"name":4326}}',
            '{"type":"name","properties":["EPSG:4326"]}',
            '{"type":"name","properties":null}',
            '{"type":"name","name":"EPSG:4326"}',
            '{"type":"EPSG","properties":{"code":"4326abc"}}',
            '{"type":"EPSG","properties":{"code":[4326]}}',
            '{"type":"EPSG","properties":{"code":true}}',
            '{"type":"EPSG","properties":{"name":"EPSG:4326"}}',
            '{"type":"name","properties":{"code":4326}}',
            '{"type":"OGC","properties":{"name":"EPSG:4326"}}',
            '{"type":"ogcx","properties":{"urn":"urn:ogc:def:crs:EPSG::4326"}}',
            '{"properties":{"name":"EPSG:4326"}}',
            '{"type":5,"properties":{"name":"EPSG:4326"}}',
            "true",
            "4326",
            '""',
            "'EPSG:27700'",
            "nan",
            *_WGS84_LOOKALIKES,
        ],
    )
    def test_anything_short_of_a_listed_spelling_declares_another_crs(
        self, crs, chunk_bytes
    ):
        """The list of WGS 84 spellings is exact. A near miss gets the prompt
        for a CRS, never the benefit of the doubt."""
        assert _scan(_collection(before=f'"crs":{crs},')) is True

    @pytest.mark.parametrize("gap", ["", " ", " \n\t "])
    def test_a_null_crs_declares_none(self, gap, chunk_bytes):
        assert _scan(_collection(before=f'"crs":{gap}null{gap},')) is False
        assert _scan(_collection(after=f',"crs":{gap}null{gap}')) is False
        assert _scan(_collection(before=f'"crs":null,"CRS":{_LINK},')) is False

    def test_a_file_with_no_crs_member_declares_none(self, chunk_bytes):
        assert _scan(_collection()) is False

    def test_a_byte_order_mark_and_leading_space_are_skipped(self, chunk_bytes):
        document = b"\xef\xbb\xbf \n" + _collection(before=f'"crs":{_LINK},')
        assert _scan(document) is True

    def test_text_that_looks_like_structure_inside_strings_is_ignored(
        self, chunk_bytes
    ):
        """Quotes, braces, brackets and backslashes in string values, and a
        value that spells the member name, do not move the scan off the root."""
        awkward = json.dumps(
            {
                "name": 'a "crs": {"type":"link"} ]}',
                "path": "C:\\data\\",
                "note": "crs",
                "it's": '\\"',
            }
        )
        feature = _FEATURE.replace('{"name":"a"}', awkward)
        before = '"name":"crs","crs_note":"{[",'
        assert _scan(_collection(before=before, feature=feature)) is False
        assert (
            _scan(_collection(before=before, feature=feature, after=f',"crs":{_LINK}'))
            is True
        )

    def test_a_link_after_many_chunks_of_features_is_found(self, monkeypatch):
        """The whole document is read: there is no size past which a ``crs``
        member at the end goes unseen."""
        monkeypatch.setattr(geojson_crs, "_CHUNK_BYTES", 4096)
        features = ",".join([_FEATURE] * 5000)
        assert len(features) > 100 * 4096
        assert _scan(_collection(feature=features, after=f',"crs":{_LINK}')) is True
        assert _scan(_collection(feature=features, after=f',"crs":{_CRS84}')) is False

    def test_the_file_is_read_in_bounded_chunks_at_most_twice(
        self, tmp_path, monkeypatch
    ):
        opened: list[io.BytesIO] = []

        class _Counting(io.BytesIO):
            def read(self, size=-1):
                assert size == geojson_crs._CHUNK_BYTES, "an unbounded read"
                return super().read(size)

        def _open(path, mode):
            opened.append(_Counting(Path(path).read_bytes()))
            return opened[-1]

        monkeypatch.setattr(geojson_crs, "open", _open, raising=False)
        features = ",".join([_FEATURE] * 50_000)
        plain = _geojson(tmp_path, _collection(feature=features))
        linked = _geojson(
            tmp_path, _collection(feature=features, after=f',"crs":{_LINK}')
        )

        assert _declares(plain) is False
        assert len(opened) == 1
        assert _declares(linked) is True
        assert len(opened) == 3

    def test_a_long_string_is_passed_over_without_being_held(self, monkeypatch):
        monkeypatch.setattr(geojson_crs, "_CHUNK_BYTES", 4096)
        long_value = json.dumps("{" * (4 * geojson_crs._CRS_MEMBER_MAX_BYTES))
        document = _collection(before=f'"description":{long_value},"crs":{_CRS84},')
        assert _scan(document) is False

    @pytest.mark.parametrize(
        "document",
        [
            # Cut off inside the CRS member, and right after its name.
            _collection(before=f'"crs":{_CRS84},')[:60],
            b'{"type":"FeatureCollection","crs"',
            # A CRS member too large to be read.
            _collection(
                before='"crs":{"type":"name","pad":"%s"},'
                % ("x" * (geojson_crs._CRS_MEMBER_MAX_BYTES + 1))
            ),
            # A CRS member that is not JSON as the standard library reads it.
            _collection(before="\"crs\":{'type':'name'},"),
            # Comments around the CRS member's name, which GDAL would skip.
            *((form % _CRS84).encode() for form in _COMMENT_FORMS.values()),
            # A name whose string runs past what the scan holds.
            _collection(
                before='"crs\\u0000%s":%s,'
                % ("x" * geojson_crs._CRS_MEMBER_MAX_BYTES, _CRS84)
            ),
        ],
        ids=[
            "cut-in-the-member",
            "cut-after-the-name",
            "oversized-crs",
            "unparsed-crs",
            *(f"comment-{form}" for form in _COMMENT_FORMS),
            "oversized-name",
        ],
    )
    def test_a_document_that_cannot_be_followed_is_unresolved(
        self, document, chunk_bytes
    ):
        """The rule for a document the scan cannot follow as far as its last
        ``crs`` name: the CRS is unresolved, never assumed to be WGS 84."""
        assert _scan(document) is True

    @pytest.mark.parametrize(
        ("document", "expected"),
        [
            (_collection()[:40], False),
            (b"", False),
            (_collection(feature=_FEATURE + " /* note */"), False),
            (_collection(before=f'"crs":{_CRS84},')[:-1], False),
            (_collection(before=f'"crs":{_LINK},')[:-1], True),
            (_collection(before=f'"crs":{_LINK},', feature="/* note */"), True),
        ],
        ids=[
            "no-crs-cut-short",
            "empty",
            "no-crs-comment",
            "name-then-cut-short",
            "link-then-cut-short",
            "link-then-comment",
        ],
    )
    def test_a_document_is_followed_only_as_far_as_its_last_crs_name(
        self, document, expected, chunk_bytes
    ):
        """Nothing after the last text that could name a CRS member can change
        the answer, so what follows it is not read for structure."""
        assert _scan(document) is expected

    @pytest.mark.parametrize(
        "name",
        ['"crs"', '"CRS"', "'cRs'", '"\\u0063\\u0052\\u0073"', '"crs\\u0000"'],
    )
    def test_a_crs_name_split_across_reads_is_still_seen(self, name):
        """The first read looks for the name with a pattern, which must not
        lose a spelling that straddles two chunks, wherever the cut falls."""
        document = _collection(after=",%s:%s" % (name, _LINK))
        at = document.index(name.encode())
        for cut in range(at, at + len(name) + 1):
            parts = [document[:cut], document[cut:]]
            assert geojson_crs._declares_other(lambda: iter(parts), math.inf) is True

    def test_a_scan_past_its_deadline_stops(self, tmp_path):
        expired = time.monotonic() - 1
        for path in (
            _geojson(tmp_path, _collection()),
            _zip(tmp_path, _collection(before=f'"crs":{_LINK},')),
        ):
            with pytest.raises(geojson_crs.CrsScanTimedOut):
                geojson_crs.declares_other_crs(str(path), expired)

    @pytest.mark.parametrize(
        "document",
        [
            b'[{"crs":%s}]' % _LINK.encode(),
            b"callback(%s)" % _collection(before=f'"crs":{_LINK},'),
            b"JSONP(%s)" % _collection(before=f'"crs":{_LINK},'),
        ],
        ids=["array", "other-wrapper", "upper-case-wrapper"],
    )
    def test_a_document_gdal_would_not_open_has_no_crs(self, document, chunk_bytes):
        assert _scan(document) is False


def _zip(tmp_path: Path, document: bytes, member: str = "parcels.geojson") -> Path:
    path = tmp_path / f"{uuid.uuid4().hex[:8]}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, document)
    return path


def _geojson(tmp_path: Path, document: bytes, suffix: str = ".geojson") -> Path:
    path = tmp_path / f"{uuid.uuid4().hex[:8]}{suffix}"
    path.write_bytes(document)
    return path


_CONTAINERS = {"top-level": _geojson, "zip-member": _zip}


class TestAZipMember:
    def test_a_member_with_a_link_crs_answers_for_the_archive(self, tmp_path):
        linked = _zip(tmp_path, _collection(before=f'"crs":{_LINK},'))
        named = _zip(tmp_path, _collection(before=f'"crs":{_NAME},'))
        wgs84 = _zip(tmp_path, _collection(before=f'"crs":{_CRS84},'))
        assert _declares(linked) is True
        assert _declares(named) is True
        assert _declares(wgs84) is False

    def test_the_archive_checks_run_before_a_member_is_read(
        self, tmp_path, monkeypatch
    ):
        path = _zip(tmp_path, _collection(before=f'"crs":{_LINK},'))
        opened: list[str] = []
        real_open = zipfile.ZipFile.open

        def _refuse(file_path):
            assert not opened
            raise UnsafeUploadError("refused first", code="zip_bomb_ratio")

        monkeypatch.setattr(geojson_crs, "validate_zip_safety", _refuse)
        monkeypatch.setattr(
            zipfile.ZipFile,
            "open",
            lambda self, *a, **k: opened.append("member") or real_open(self, *a, **k),
        )
        with pytest.raises(UnsafeUploadError, match="refused first"):
            _declares(path)
        assert opened == []

    def test_member_reads_are_held_to_the_decompression_budget(
        self, tmp_path, monkeypatch
    ):
        path = _zip(tmp_path, _collection(feature=",".join([_FEATURE] * 100)))
        monkeypatch.setattr(geojson_crs, "MAX_DECOMPRESSED_BYTES", 1024)
        with pytest.raises(UnsafeUploadError) as refused:
            _declares(path)
        assert refused.value.code == "zip_bomb_unpacked_size"

    def test_the_second_read_of_a_member_is_not_charged_again(
        self, tmp_path, monkeypatch
    ):
        document = _collection(
            feature=",".join([_FEATURE] * 100), after=f',"crs":{_LINK}'
        )
        monkeypatch.setattr(geojson_crs, "MAX_DECOMPRESSED_BYTES", len(document))
        assert _declares(_zip(tmp_path, document)) is True


def test_the_missing_crs_gate_does_not_assume_wgs84_for_an_unresolved_crs():
    gate = dict(
        file_path="parcels.geojson",
        has_geometry=True,
        detected_srid=None,
        srid_override=None,
    )
    assert check_missing_crs(**gate) is None
    assert "Missing CRS" in (check_missing_crs(**gate, crs_unresolved=True) or "")
    assert (
        check_missing_crs(**{**gate, "srid_override": 27700}, crs_unresolved=True)
        is None
    )


def test_the_missing_crs_gate_reads_a_geojson_zip_member_as_the_bare_file():
    gate = dict(
        file_path="parcels.zip",
        has_geometry=True,
        detected_srid=None,
        srid_override=None,
    )
    assert check_missing_crs(**gate, driver="GeoJSON") is None
    assert "Missing CRS" in (
        check_missing_crs(**gate, driver="GeoJSON", crs_unresolved=True) or ""
    )
    assert "Missing CRS" in (check_missing_crs(**gate, driver="ESRI Shapefile") or "")


async def _gdal_srid(path: Path) -> int | None:
    """What GDAL itself reports, with the scan switched off."""
    with patch.object(geojson_crs, "declares_other_crs", lambda *args: False):
        return (await ogr.run_ogrinfo(str(path))).get("srid")


@needs_gdal
@pytest.mark.anyio
class TestAgainstRealGdal:
    """Both halves of the assumption the scan rests on, read from GDAL."""

    @pytest.mark.parametrize(
        ("coordinates", "fallback"),
        [("[530000,180000]", 4326), ("[530000,180000,12]", 4979)],
        ids=["2d", "3d"],
    )
    async def test_gdal_reports_wgs84_for_a_link_it_cannot_fetch(
        self, tmp_path, coordinates, fallback
    ):
        """The fallback this fix overrides. A GDAL that reports something
        else here needs ``GEOJSON_FALLBACK_SRIDS`` looked at again."""
        feature = _FEATURE.replace("[530000,180000]", coordinates)
        path = _geojson(
            tmp_path, _collection(before=f'"crs":{_LINK},', feature=feature)
        )

        assert await _gdal_srid(path) == fallback
        assert fallback in geojson_crs.GEOJSON_FALLBACK_SRIDS
        info = await ogr.run_ogrinfo(str(path))
        assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    @pytest.mark.parametrize("placement", _READ_PLACEMENTS)
    async def test_gdal_reads_the_crs_where_the_scan_looks(self, tmp_path, placement):
        named = _geojson(tmp_path, _READ_PLACEMENTS[placement](_NAME))
        linked = _geojson(tmp_path, _READ_PLACEMENTS[placement](_LINK))

        assert await _gdal_srid(named) == 27700
        assert await _gdal_srid(linked) == 4326
        assert _declares(linked) is True
        info = await ogr.run_ogrinfo(str(named))
        assert (info["srid"], info.get("crs_unresolved")) == (27700, None)

    @pytest.mark.parametrize("placement", _UNREAD_PLACEMENTS)
    async def test_gdal_ignores_the_member_where_the_scan_ignores_it(
        self, tmp_path, placement
    ):
        named = _geojson(tmp_path, _UNREAD_PLACEMENTS[placement](_NAME))

        assert await _gdal_srid(named) == 4326
        assert _declares(named) is False
        info = await ogr.run_ogrinfo(
            str(_geojson(tmp_path, _UNREAD_PLACEMENTS[placement](_LINK)))
        )
        assert (info["srid"], info.get("crs_unresolved")) == (4326, None)

    @pytest.mark.parametrize("form", _COMMENT_FORMS)
    async def test_gdal_reads_past_a_comment_the_scan_stops_at(self, tmp_path, form):
        """GDAL reads the member through the comment, so the scan may not
        answer that there is none: it reports the CRS unresolved."""
        named = _geojson(tmp_path, (_COMMENT_FORMS[form] % _NAME).encode())
        linked = _geojson(tmp_path, (_COMMENT_FORMS[form] % _LINK).encode())

        assert await _gdal_srid(named) == 27700
        assert await _gdal_srid(linked) == 4326
        info = await ogr.run_ogrinfo(str(linked))
        assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    @pytest.mark.parametrize("case", _REPEATED)
    async def test_gdal_resolves_a_repeated_member_as_the_scan_does(
        self, tmp_path, case
    ):
        document, link_is_used = _repeated(case, _NAME)
        path = _geojson(tmp_path, document)

        assert await _gdal_srid(path) == (4326 if link_is_used else 27700)
        info = await ogr.run_ogrinfo(str(path))
        assert (info["srid"], info.get("crs_unresolved")) == (
            (None, True) if link_is_used else (27700, None)
        )
        assert _declares(_geojson(tmp_path, _repeated(case, _CRS84)[0])) is link_is_used

    @pytest.mark.parametrize("declaration", _EPSG_DECLARATIONS)
    async def test_every_spelling_gdal_resolves_reads_wgs84_with_no_flag(
        self, tmp_path, declaration
    ):
        """Each form is one GDAL resolves, shown with a projected code, and
        with a WGS 84 code in it the file is not flagged."""

        def _file(code: str) -> Path:
            crs = declaration.replace("@", code)
            return _geojson(tmp_path, _collection(before=f'"crs":{crs},'))

        assert await _gdal_srid(_file("27700")) == 27700
        for code in (4326, 4979):
            info = await ogr.run_ogrinfo(str(_file(str(code))))
            assert (info["srid"], info.get("crs_unresolved")) == (code, None)

    @pytest.mark.parametrize("crs", _WGS84_DECLARATIONS)
    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_wgs84_by_another_name_reads_with_no_flag(
        self, tmp_path, container, crs
    ):
        """GDAL's own answer for each is pinned, so one that starts to mean
        another CRS to GDAL fails here."""
        path = _CONTAINERS[container](tmp_path, _collection(before=f'"crs":{crs},'))

        assert await _gdal_srid(path) == _WGS84_DECLARATIONS[crs]
        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert info["srid"] == _WGS84_DECLARATIONS[crs]
            assert info.get("crs_unresolved") is None

    @pytest.mark.parametrize("case", _UNRESOLVED_DECLARATIONS)
    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_declaration_gdal_cannot_use_is_reported_as_unresolved(
        self, tmp_path, container, case
    ):
        """GDAL answers its fallback, or no EPSG code, for each of these. The
        answer is pinned: a GDAL that resolves one is trusted from then on."""
        crs, gdal_answer = _UNRESOLVED_DECLARATIONS[case]
        path = _CONTAINERS[container](tmp_path, _collection(after=f',"crs":{crs}'))

        assert await _gdal_srid(path) == gdal_answer
        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    @pytest.mark.parametrize("crs", _WGS84_LOOKALIKES)
    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_near_spelling_of_wgs84_is_reported_as_unresolved(
        self, tmp_path, container, crs
    ):
        """GDAL's answer for each is pinned beside the flag."""
        path = _CONTAINERS[container](tmp_path, _collection(after=f',"crs":{crs}'))

        assert await _gdal_srid(path) == _WGS84_LOOKALIKES[crs]
        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    async def test_a_null_crs_reads_as_before(self, tmp_path):
        """GDAL stops at the first ``crs`` member, a null one included."""
        for before in ('"crs":null,', f'"crs":null,"CRS":{_NAME},'):
            path = _geojson(tmp_path, _collection(before=before))
            assert await _gdal_srid(path) == 4326
            info = await ogr.run_ogrinfo(str(path))
            assert (info["srid"], info.get("crs_unresolved")) == (4326, None)

    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_link_crs_is_reported_as_unresolved(self, tmp_path, container):
        path = _CONTAINERS[container](tmp_path, _collection(before=f'"crs":{_LINK},'))

        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert info["geometry_type"] == "Point"
            assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    async def test_a_json_suffix_is_held_to_the_same_rule(self, tmp_path):
        path = _geojson(tmp_path, _collection(after=f',"crs":{_LINK}'), suffix=".json")
        info = await ogr.run_ogrinfo(str(path))
        assert (info["srid"], info.get("crs_unresolved")) == (None, True)

    @pytest.mark.parametrize("container", _CONTAINERS)
    @pytest.mark.parametrize(
        ("before", "srid"),
        [(f'"crs":{_NAME},', 27700), ("", 4326)],
        ids=["name-crs", "no-crs"],
    )
    async def test_a_name_crs_and_no_crs_read_as_before(
        self, tmp_path, container, before, srid
    ):
        path = _CONTAINERS[container](tmp_path, _collection(before=before))

        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert (info["srid"], info.get("crs_unresolved")) == (srid, None)

    @pytest.mark.parametrize("container", _CONTAINERS)
    @pytest.mark.parametrize(
        ("crs", "unresolved"),
        [
            (_UNRESOLVED_DECLARATIONS["esri-code"][0], True),
            (_UNRESOLVED_DECLARATIONS["proj-string"][0], True),
            (_name("urn:ogc:def:crs:OGC::CRS84"), None),
            (_name("OGC:CRS84h"), None),
        ],
        ids=["esri-code", "proj-string", "crs84", "crs84h"],
    )
    async def test_a_named_collection_with_no_epsg_code_is_judged_by_gdals_crs(
        self, tmp_path, container, crs, unresolved
    ):
        """GDAL reads the CRS from the collection and finds no EPSG code; only
        CRS84 is taken as WGS 84."""
        path = _CONTAINERS[container](tmp_path, _named_collection(crs))

        assert _declares(path) is bool(unresolved)
        assert await _gdal_srid(path) is None
        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert (info["layer_name"], info["srid"]) == ("roads", None)
            assert info.get("crs_unresolved") is unresolved

    @pytest.mark.parametrize("container", _CONTAINERS)
    @pytest.mark.parametrize(
        "crs",
        [
            _LINK,
            _name("NAD83 / UTM zone 18N"),
            '{"type":"proj4","properties":{"proj4":"+proj=utm +zone=18"}}',
        ],
        ids=["link", "unknown-name", "proj4"],
    )
    async def test_a_named_collection_with_a_crs_gdal_cannot_read_is_unresolved(
        self, tmp_path, container, crs
    ):
        """GDAL falls back to EPSG:4326 for the collection's own ``crs``, so
        only the scan can tell it from WGS 84."""
        path = _CONTAINERS[container](tmp_path, _named_collection(crs))

        assert await _gdal_srid(path) == 4326
        for info in (
            await ogr.run_ogrinfo(str(path)),
            await ogr.run_ogrinfo_preview(str(path)),
        ):
            assert (info["layer_name"], info["srid"]) == ("roads", None)
            assert info.get("crs_unresolved") is True

    async def test_a_crs_property_of_another_member_is_not_the_layers_crs(
        self, tmp_path
    ):
        """A feature's own ``crs`` property sits in a member that is not the
        layer, and GDAL does not read it."""
        feature = (
            '{"type":"Feature","properties":{"crs":"EPSG:27700"},'
            '"geometry":{"type":"Point","coordinates":[1,2]}}'
        )
        path = _geojson(tmp_path, feature.encode())

        info = await ogr.run_ogrinfo(str(path))
        assert (info["srid"], info.get("crs_unresolved")) == (4326, None)

    async def test_the_text_report_leaves_a_layer_with_no_epsg_code_to_the_scan(
        self, tmp_path
    ):
        """ogrinfo's text output names no CRS identifier, so a layer it gives
        no EPSG code is judged by the scan alone, as the JSON path judges a
        root ``crs``."""
        crs84 = _geojson(
            tmp_path,
            _collection(before=f'"crs":{_name("urn:ogc:def:crs:OGC::CRS84")},'),
        )
        esri = _geojson(
            tmp_path,
            _collection(before=f'"crs":{_UNRESOLVED_DECLARATIONS["esri-code"][0]},'),
        )
        for path, unresolved in ((crs84, None), (esri, True)):
            report = subprocess.run(
                ["ogrinfo", "-so", str(path), path.stem],
                capture_output=True,
                text=True,
            )
            info = ogr._parse_text_ogrinfo(report.stdout)
            assert (info["driver"], info["srid"]) == ("GeoJSON", None)
            assert info["geometry_type"] == "Point"
            assert "crs_id" not in info
            info = await geojson_crs.flag_unresolved_crs(str(path), info)
            assert info.get("crs_unresolved") is unresolved


_SCANNED = {"driver": "GeoJSON", "geometry_type": "Point", "srid": 4326}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("crs_id", "scanned", "unresolved"),
    [
        ("ESRI:102100", False, True),
        (None, False, True),
        ("OGC:CRS84", True, None),
        ("OGC:CRS84h", True, None),
    ],
    ids=["esri", "none", "crs84", "crs84h"],
)
async def test_only_a_reported_crs_id_settles_a_layer_without_the_scan(
    monkeypatch, crs_id, scanned, unresolved
):
    """A ``crs_id`` that is not CRS84 flags the layer unscanned; a CRS84 one,
    or no ``crs_id`` key at all, leaves the answer to the scan."""
    scans: list[str] = []
    monkeypatch.setattr(
        geojson_crs,
        "declares_other_crs",
        lambda file_path, deadline, layer_name=None: scans.append(file_path) or False,
    )
    reported = {**_SCANNED, "srid": None, "crs_id": crs_id}
    info = await geojson_crs.flag_unresolved_crs("roads.geojson", reported)
    assert (bool(scans), info.get("crs_unresolved")) == (scanned, unresolved)

    scans.clear()
    unreported = {**_SCANNED, "srid": None}
    info = await geojson_crs.flag_unresolved_crs("roads.geojson", unreported)
    assert (scans, info.get("crs_unresolved")) == (["roads.geojson"], None)


class _Scans:
    """Scans that start, wait to be released and end on the event loop, with
    the order they did so. Stands in for the thread a real scan runs in."""

    def __init__(self) -> None:
        self.order: list[tuple[str, str]] = []
        self.release: dict[str, asyncio.Event] = {}
        self.deadlines: dict[str, float] = {}

    async def run(self, fn, file_path: str, deadline: float, layer_name=None) -> bool:
        self.order.append(("start", file_path))
        self.deadlines[file_path] = deadline
        await self.release.setdefault(file_path, asyncio.Event()).wait()
        self.order.append(("end", file_path))
        return False

    def start(self, file_path: str, *, held: bool = True) -> asyncio.Task:
        """Scan ``file_path``; ``held`` until its release event is set."""
        event = self.release.setdefault(file_path, asyncio.Event())
        if not held:
            event.set()
        return asyncio.ensure_future(
            geojson_crs.flag_unresolved_crs(file_path, dict(_SCANNED))
        )


@pytest.fixture
def scans(monkeypatch) -> _Scans:
    stub = _Scans()
    monkeypatch.setattr(geojson_crs, "run_in_thread_draining", stub.run)
    monkeypatch.setattr(geojson_crs, "_scan_turn", None)
    return stub


async def _until_queued_tasks_have_run() -> None:
    """Tasks run in the order they were created, so a task made now finishes
    after every earlier one has run as far as it can."""

    async def _nothing() -> None:
        return None

    await asyncio.ensure_future(_nothing())


@pytest.mark.anyio
class TestOneScanAtATime:
    async def test_two_files_are_scanned_one_after_the_other(self, scans):
        first, second = scans.start("a"), scans.start("b", held=False)
        await _until_queued_tasks_have_run()
        assert scans.order == [("start", "a")]

        scans.release["a"].set()
        await asyncio.gather(first, second)

        assert scans.order == [
            ("start", "a"),
            ("end", "a"),
            ("start", "b"),
            ("end", "b"),
        ]

    async def test_the_wait_for_a_turn_counts_against_the_deadline(
        self, scans, monkeypatch
    ):
        """The deadline a scan is handed is fixed when its caller starts to
        wait, so time spent behind another file is not given back."""
        now = [1000.0]
        monkeypatch.setattr(
            geojson_crs, "time", SimpleNamespace(monotonic=lambda: now[0])
        )
        bound = geojson_crs.CRS_SCAN_TIMEOUT_SECONDS
        first, second = scans.start("a"), scans.start("b", held=False)
        await _until_queued_tasks_have_run()

        now[0] += 50
        scans.release["a"].set()
        await asyncio.gather(first, second)

        assert scans.deadlines == {"a": 1000 + bound, "b": 1000 + bound}

    async def test_a_file_whose_turn_does_not_come_in_time_fails_as_a_timeout(
        self, scans, monkeypatch
    ):
        first = scans.start("a")
        await _until_queued_tasks_have_run()
        monkeypatch.setattr(geojson_crs, "CRS_SCAN_TIMEOUT_SECONDS", 0.01)
        waiting = scans.start("b", held=False)
        await _until_queued_tasks_have_run()
        # Set after the waiter's own timer, so it can only fire second. A wait
        # with no deadline then gets its turn and fails the check below,
        # where it would otherwise hang.
        backstop = asyncio.get_running_loop().call_later(1, scans.release["a"].set)

        with pytest.raises(ogr.IngestionError, match="waiting for another file"):
            await waiting

        backstop.cancel()
        scans.release["a"].set()
        await first
        assert scans.order == [("start", "a"), ("end", "a")]

    async def test_a_cancelled_wait_leaves_the_turn_with_its_holder(self, scans):
        first, waiting = scans.start("a"), scans.start("b")
        await _until_queued_tasks_have_run()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        third = scans.start("c", held=False)
        await _until_queued_tasks_have_run()
        assert scans.order == [("start", "a")]

        scans.release["a"].set()
        await asyncio.gather(first, third)
        assert scans.order == [
            ("start", "a"),
            ("end", "a"),
            ("start", "c"),
            ("end", "c"),
        ]

    async def test_a_cancelled_scan_gives_up_its_turn(self, scans):
        first = scans.start("a")
        await _until_queued_tasks_have_run()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert not geojson_crs._scan_turn[1].locked()
        await scans.start("b", held=False)
        assert scans.order == [("start", "a"), ("start", "b"), ("end", "b")]

    async def test_a_cancelled_scan_keeps_its_turn_until_its_thread_is_done(
        self, monkeypatch
    ):
        """With a real thread: the caller is cancelled while its scan runs,
        and the next file is not read until that thread has returned."""
        loop = asyncio.get_running_loop()
        order: list[tuple[str, str]] = []
        running, let_go = asyncio.Event(), threading.Event()

        def _scan(file_path: str, deadline: float, layer_name=None) -> bool:
            order.append(("start", file_path))
            if file_path == "a":
                loop.call_soon_threadsafe(running.set)
                let_go.wait()
            order.append(("end", file_path))
            return False

        monkeypatch.setattr(geojson_crs, "declares_other_crs", _scan)
        monkeypatch.setattr(geojson_crs, "_scan_turn", None)
        first = asyncio.ensure_future(
            geojson_crs.flag_unresolved_crs("a", dict(_SCANNED))
        )
        try:
            await running.wait()
            first.cancel()
            second = asyncio.ensure_future(
                geojson_crs.flag_unresolved_crs("b", dict(_SCANNED))
            )
            await _until_queued_tasks_have_run()
            assert not first.done()
            assert order == [("start", "a")]
        finally:
            let_go.set()

        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert order == [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")]


async def _pending_job(
    session, path: Path, *, srid_override: int | None = None
) -> IngestJob:
    metadata: dict = {"title": f"Link CRS {uuid.uuid4().hex[:8]}"}
    if srid_override is not None:
        metadata["srid_override"] = srid_override
    job = IngestJob(
        source_filename=path.name,
        file_path=str(path),
        created_by=await get_user_id(session, "admin"),
        status="pending",
        attempt_id=uuid.uuid4(),
        user_metadata=metadata,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def _run_import(task, **kwargs) -> None:
    with (
        patch("app.processing.ingest.metadata.grant_reader_access", AsyncMock()),
        patch(
            "app.processing.ingest.publish_followups.invalidate_catalog_cache",
            AsyncMock(),
        ),
        patch("app.processing.embeddings.helpers.defer_embedding", AsyncMock()),
    ):
        await task.func(**kwargs)


async def _import(session, job: IngestJob) -> IngestJob:
    job_id = job.id
    await _run_import(
        ingest_file,
        job_id=str(job_id),
        file_path=job.file_path,
        user_id=str(job.created_by),
        attempt_id=str(job.attempt_id),
    )
    session.expire_all()
    return await session.get(IngestJob, job_id)


async def _stored_point(session, job: IngestJob) -> tuple[int, float, float]:
    """The SRID and coordinates the import stored for the file's one point."""
    dataset = await session.get(Dataset, job.dataset_id)
    assert dataset.srid == (job.user_metadata or {}).get("srid_override", 4326)
    return tuple(
        (
            await session.execute(
                text(
                    "SELECT ST_SRID(geom), ST_X(ST_GeometryN(geom, 1)), "
                    f'ST_Y(ST_GeometryN(geom, 1)) FROM data."{dataset.table_name}"'
                )
            )
        ).one()
    )


_OTHER_DOORS = [_LINK, _name("NAD83 / UTM zone 18N")]


@needs_gdal
@pytest.mark.anyio
@pytest.mark.requires_ogr2ogr
class TestTheDoors:
    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_the_preview_reports_no_crs_and_the_flag(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        job_ids,  # noqa: F811
        container,
    ):
        path = _CONTAINERS[container](tmp_path, _collection(before=f'"crs":{_LINK},'))
        job = await _pending_job(test_db_session, path)
        job_ids.append(job.id)

        response = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["crs"], body["crs_unresolved"]) == (None, True)
        assert body["geometry_type"] == "Point"

    async def test_the_preview_of_a_plain_file_carries_the_flag_unset(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        job_ids,  # noqa: F811
    ):
        job = await _pending_job(test_db_session, _geojson(tmp_path, _collection()))
        job_ids.append(job.id)

        response = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["crs"], body["crs_unresolved"]) == (4326, False)

    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_an_import_without_an_override_fails_as_missing_crs(
        self,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        container,
    ):
        path = _CONTAINERS[container](tmp_path, _collection(before=f'"crs":{_LINK},'))
        job = await _pending_job(test_db_session, path)
        job_ids.append(job.id)

        finished = await _import(test_db_session, job)

        assert (finished.status, finished.error_code) == ("failed", "missing_crs")
        assert finished.dataset_id is None

    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_an_import_with_an_override_keeps_the_geometry_in_place(
        self,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        container,
    ):
        path = _CONTAINERS[container](tmp_path, _collection(after=f',"crs":{_LINK}'))
        job = await _pending_job(test_db_session, path, srid_override=27700)
        job_ids.append(job.id)

        finished = await _import(test_db_session, job)

        assert (finished.status, finished.error_message) == ("complete", None)
        dataset = await test_db_session.get(Dataset, finished.dataset_id)
        assert dataset.srid == 27700
        stored = (
            await test_db_session.execute(
                text(
                    "SELECT ST_SRID(geom), ST_X(ST_GeometryN(geom, 1)), "
                    "ST_Y(ST_GeometryN(geom, 1)), ST_X(ST_GeometryN(geom_4326, 1)), "
                    f'ST_Y(ST_GeometryN(geom_4326, 1)) FROM data."{dataset.table_name}"'
                )
            )
        ).one()
        assert stored[:3] == (27700, _EASTING, _NORTHING)
        # Central London, which is where the easting and northing point.
        assert stored[3:] == pytest.approx((-0.128, 51.504), abs=0.01)

    @pytest.mark.parametrize("case", _UNRESOLVED_DECLARATIONS)
    async def test_a_declaration_gdal_cannot_use_is_asked_for_at_each_door(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        case,
    ):
        """The preview flags it, the import refuses it, and with an override
        the coordinates are stored where the file has them."""
        crs = _UNRESOLVED_DECLARATIONS[case][0]
        document = _collection(before=f'"crs":{crs},')
        job = await _pending_job(test_db_session, _geojson(tmp_path, document))
        job_ids.append(job.id)

        preview = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )
        assert preview.status_code == 200, preview.text
        assert (preview.json()["crs"], preview.json()["crs_unresolved"]) == (None, True)

        refused = await _import(test_db_session, job)
        assert (refused.status, refused.error_code) == ("failed", "missing_crs")
        assert refused.dataset_id is None

        job = await _pending_job(
            test_db_session, _geojson(tmp_path, document), srid_override=27700
        )
        job_ids.append(job.id)
        finished = await _import(test_db_session, job)
        assert (finished.status, finished.error_message) == ("complete", None)
        assert await _stored_point(test_db_session, finished) == (
            27700,
            _EASTING,
            _NORTHING,
        )

    @pytest.mark.parametrize(
        "case", ["name-not-a-code", "esri-code", "nad83-as-crs83", "proj-string"]
    )
    async def test_a_zip_member_with_an_unknown_name_is_refused_without_an_override(
        self,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        case,
    ):
        crs = _UNRESOLVED_DECLARATIONS[case][0]
        path = _zip(tmp_path, _collection(after=f',"crs":{crs}'))
        job = await _pending_job(test_db_session, path)
        job_ids.append(job.id)

        finished = await _import(test_db_session, job)

        assert (finished.status, finished.error_code) == ("failed", "missing_crs")

    @pytest.mark.parametrize("container", _CONTAINERS)
    @pytest.mark.parametrize(
        "crs",
        [
            _CRS84,
            _name("urn:ogc:def:crs:OGC::CRS84"),
            _name("EPSG:4326"),
            _name("http://www.opengis.net/def/crs/OGC/1.3/CRS84"),
            '{"type":"EPSG","properties":{"code":4326}}',
            "null",
        ],
        ids=[
            "crs84-urn",
            "crs84-urn-no-version",
            "epsg-4326",
            "crs84-url",
            "epsg-type",
            "null",
        ],
    )
    async def test_a_declared_wgs84_imports_with_no_prompt(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        container,
        crs,
    ):
        document = _collection(
            before=f'"crs":{crs},',
            feature=_FEATURE.replace("[530000,180000]", "[-0.1276,51.5072]"),
        )
        path = _CONTAINERS[container](tmp_path, document)
        job = await _pending_job(test_db_session, path)
        job_ids.append(job.id)

        preview = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["crs_unresolved"] is False

        finished = await _import(test_db_session, job)
        assert (finished.status, finished.error_message) == ("complete", None)
        assert await _stored_point(test_db_session, finished) == (
            4326,
            pytest.approx(-0.1276),
            pytest.approx(51.5072),
        )

    async def test_a_scan_past_its_deadline_fails_as_an_ogrinfo_timeout_does(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        monkeypatch,
        store,  # noqa: F811
        job_ids,  # noqa: F811
    ):
        """Neither answer is given: the preview is refused and the import
        fails, through the error ogrinfo's own timeout raises."""

        def _timed_out(file_path, deadline, layer_name=None):
            assert deadline <= time.monotonic() + geojson_crs.CRS_SCAN_TIMEOUT_SECONDS
            raise geojson_crs.CrsScanTimedOut

        monkeypatch.setattr(geojson_crs, "declares_other_crs", _timed_out)
        path = _geojson(tmp_path, _collection(before=f'"crs":{_LINK},'))
        with pytest.raises(ogr.IngestionError, match="timed out after 120s"):
            await ogr.run_ogrinfo(str(path))

        job = await _pending_job(test_db_session, path)
        job_ids.append(job.id)
        response = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "preview_failed"

        job_id = job.id
        with pytest.raises(ogr.IngestionError, match="timed out"):
            await _import(test_db_session, job)
        test_db_session.expire_all()
        finished = await test_db_session.get(IngestJob, job_id)
        assert finished.status == "failed"
        assert finished.error_code != "missing_crs"
        assert finished.dataset_id is None

    @pytest.mark.parametrize("crs", _OTHER_DOORS, ids=["link", "unknown-name"])
    async def test_a_manifest_source_is_held_to_the_same_gate(
        self,
        test_db_session,
        clean_tables,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        crs,
    ):
        uri = f"link-crs/{uuid.uuid4().hex[:8]}.geojson"
        staged = Path(settings.upload_staging_dir) / uri
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(_collection(before=f'"crs":{crs},'))
        request = ManifestApplyRequest.model_validate(
            {
                "manifest_version": "2",
                "client": {"id": "geolens-qgis", "version": "0.2.0"},
                "catalog": {"title": "Link CRS"},
                "datasets": [
                    {
                        "key": "link-crs-parcels",
                        "title": "Link CRS parcels",
                        "sources": [{"type": "vector", "uri": uri}],
                        "publication": {"intent": "published"},
                    }
                ],
            }
        )
        admin = (
            await test_db_session.execute(select(User).where(User.username == "admin"))
        ).scalar_one()
        defer = AsyncMock()
        try:
            with (
                patch(
                    "app.processing.ingest.service.defer_async_with_tenant", new=defer
                ),
                patch(
                    "app.processing.ingest.manifest_service._manifest_source_size_bytes",
                    new=AsyncMock(return_value=1024),
                ),
            ):
                response = await apply_manifest(
                    test_db_session,
                    request,
                    admin,
                    Request(
                        {
                            "type": "http",
                            "method": "POST",
                            "path": "/ingest/manifest/apply",
                            "headers": [],
                        }
                    ),
                )
            job_id = response.results[0].job_id
            job_ids.append(job_id)
            queued = defer.await_args.args[0]
            assert (
                getattr(queued, "name", None) or queued.job.task_name
            ) == ingest_manifest_v2_file.name

            await _run_import(ingest_manifest_v2_file, **defer.await_args.kwargs)

            test_db_session.expire_all()
            finished = await test_db_session.get(IngestJob, job_id)
            assert (finished.status, finished.error_code) == ("failed", "missing_crs")
        finally:
            staged.unlink(missing_ok=True)

    @pytest.mark.parametrize("crs", _OTHER_DOORS, ids=["link", "unknown-name"])
    async def test_a_url_import_previews_and_imports_under_the_same_rule(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        monkeypatch,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        crs,
    ):
        monkeypatch.setattr(
            "app.platform.security.validate_url_for_ssrf", _accept_any_url()
        )
        fetches = _capture_defer(monkeypatch)
        submitted = await client.post(
            "/ingest/upload/url",
            json={"url": "https://files.example.test/parcels.geojson"},
            headers=admin_auth_header,
        )
        job_id = submitted.json()["job_id"]
        job_ids.append(uuid.UUID(job_id))
        _install_body(monkeypatch, _collection(before=f'"crs":{crs},'))
        await _run_task(fetches[0])

        preview = await client.post(
            f"/ingest/preview/{job_id}", headers=admin_auth_header
        )
        assert preview.status_code == 200, preview.text
        assert (preview.json()["crs"], preview.json()["crs_unresolved"]) == (None, True)

        imports = AsyncMock()
        with patch(
            "app.processing.ingest.service.defer_async_with_tenant", new=imports
        ):
            committed = await client.post(
                f"/ingest/commit/{job_id}",
                json={"title": "Link CRS by URL"},
                headers=admin_auth_header,
            )
        assert committed.status_code == 202, committed.text
        await _run_import(ingest_file, **imports.await_args.kwargs)

        test_db_session.expire_all()
        finished = await test_db_session.get(IngestJob, uuid.UUID(job_id))
        assert (finished.status, finished.error_code) == ("failed", "missing_crs")

    @pytest.mark.parametrize("crs", _OTHER_DOORS, ids=["link", "unknown-name"])
    async def test_a_reupload_is_held_to_the_same_gate(
        self,
        client: AsyncClient,
        test_db_session,
        tmp_path,
        crs,
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Link CRS reupload",
            record_type="vector_dataset",
            geometry_type="POINT",
            feature_count=1,
            source_format="geojson",
            source_filename="parcels.geojson",
            column_info=[{"name": "name", "type": "character varying"}],
        )
        path = _geojson(tmp_path, _collection(before=f'"crs":{crs},'))
        job = IngestJob(
            dataset_id=dataset.id,
            status="pending",
            attempt_id=uuid.uuid4(),
            source_filename=path.name,
            created_by=admin_id,
            user_metadata={"reupload": True, "dataset_id": str(dataset.id)},
            file_path=str(path),
        )
        test_db_session.add(job)
        await test_db_session.commit()

        with pytest.raises(ogr.MissingCrsError):
            await reupload_file(
                job_id=str(job.id),
                dataset_id=str(dataset.id),
                file_path=str(path),
                user_id=str(admin_id),
                attempt_id=str(job.attempt_id),
            )

        await test_db_session.refresh(job)
        assert (job.status, job.error_code) == ("failed", "missing_crs_reupload")

    async def _reupload_preview(
        self,
        client,
        admin_auth_header,
        test_db_session,
        created_jobs,
        upload,
        body=None,
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            name="Link CRS reupload preview",
            record_type="vector_dataset",
            geometry_type="POINT",
            feature_count=1,
            source_format="geojson",
            source_filename="parcels.geojson",
            column_info=[{"name": "name", "type": "character varying"}],
        )
        uploaded = await client.post(
            f"/datasets/{dataset.id}/reupload",
            files={"file": upload},
            headers=admin_auth_header,
        )
        assert uploaded.status_code == 201, uploaded.text
        job_id = uploaded.json()["job_id"]
        created_jobs.append(uuid.UUID(job_id))
        return await client.post(
            f"/datasets/{dataset.id}/reupload/{job_id}/preview",
            headers=admin_auth_header,
            json=body or {},
        )

    @pytest.mark.parametrize(
        ("document", "unresolved", "required"),
        [
            (_collection(before=f'"crs":{_LINK},'), True, True),
            (_collection(), False, False),
        ],
        ids=["link-crs", "no-crs-member"],
    )
    async def test_the_reupload_preview_says_when_a_crs_is_needed(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        job_ids,  # noqa: F811
        document,
        unresolved,
        required,
    ):
        preview = await self._reupload_preview(
            client,
            admin_auth_header,
            test_db_session,
            job_ids,
            ("parcels.geojson", document, "application/json"),
        )

        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert (body["crs_unresolved"], body["crs_required"]) == (unresolved, required)
        assert (body["crs"] is None) is unresolved

    async def test_the_reupload_preview_asks_for_a_crs_a_shapefile_lacks(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        job_ids,  # noqa: F811
    ):
        source = _geojson(tmp_path, _collection())
        shape = tmp_path / "parcels.shp"
        done = subprocess.run(
            ["ogr2ogr", "-f", "ESRI Shapefile", str(shape), str(source)],
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        archive = tmp_path / "parcels.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for part in tmp_path.glob("parcels.*"):
                if part.suffix in {".shp", ".shx", ".dbf"}:
                    bundle.write(part, part.name)

        preview = await self._reupload_preview(
            client,
            admin_auth_header,
            test_db_session,
            job_ids,
            ("parcels.zip", archive.read_bytes(), "application/zip"),
        )

        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert (body["crs"], body["crs_unresolved"], body["crs_required"]) == (
            None,
            False,
            True,
        )

    async def test_the_reupload_preview_refuses_an_unassigned_srid_override(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        job_ids,  # noqa: F811
    ):
        preview = await self._reupload_preview(
            client,
            admin_auth_header,
            test_db_session,
            job_ids,
            (
                "parcels.geojson",
                _collection(before=f'"crs":{_LINK},'),
                "application/json",
            ),
            {"srid_override": 123456},
        )

        assert preview.status_code == 422, preview.text
        assert "123456 is not a known coordinate system" in preview.json()["detail"]

    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_named_collection_in_web_mercator_is_asked_for_at_each_door(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        container,
    ):
        """The preview flags it, the import refuses it, and with an override
        the coordinates are stored where the file has them."""
        document = _named_collection(_UNRESOLVED_DECLARATIONS["esri-code"][0])
        job = await _pending_job(
            test_db_session, _CONTAINERS[container](tmp_path, document)
        )
        job_ids.append(job.id)

        preview = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )
        assert preview.status_code == 200, preview.text
        assert (preview.json()["crs"], preview.json()["crs_unresolved"]) == (None, True)

        refused = await _import(test_db_session, job)
        assert (refused.status, refused.error_code) == ("failed", "missing_crs")
        assert refused.dataset_id is None

        job = await _pending_job(
            test_db_session,
            _CONTAINERS[container](tmp_path, document),
            srid_override=27700,
        )
        job_ids.append(job.id)
        finished = await _import(test_db_session, job)
        assert (finished.status, finished.error_message) == ("complete", None)
        assert await _stored_point(test_db_session, finished) == (
            27700,
            _EASTING,
            _NORTHING,
        )

    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_named_collection_in_crs84_imports_with_no_prompt(
        self,
        client: AsyncClient,
        admin_auth_header,
        test_db_session,
        tmp_path,
        store,  # noqa: F811
        job_ids,  # noqa: F811
        container,
    ):
        document = _named_collection(_name("urn:ogc:def:crs:OGC::CRS84")).replace(
            b"[530000,180000]", b"[-0.1276,51.5072]"
        )
        job = await _pending_job(
            test_db_session, _CONTAINERS[container](tmp_path, document)
        )
        job_ids.append(job.id)

        preview = await client.post(
            f"/ingest/preview/{job.id}", headers=admin_auth_header
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["crs_unresolved"] is False

        finished = await _import(test_db_session, job)
        assert (finished.status, finished.error_message) == ("complete", None)
        assert await _stored_point(test_db_session, finished) == (
            4326,
            pytest.approx(-0.1276),
            pytest.approx(51.5072),
        )

    @pytest.mark.parametrize(
        ("document", "srid"),
        [
            (_collection(before=f'"crs":{_name("urn:ogc:def:crs:OGC::CRS84")},'), 4326),
            (_collection(before=f'"crs":{_CRS84},'), 4326),
            (_named_collection(_name("urn:ogc:def:crs:OGC::CRS84")), 4326),
            (_collection(before=f'"crs":{_LINK},'), None),
            (
                _collection(
                    before=f'"crs":{_UNRESOLVED_DECLARATIONS["esri-code"][0]},'
                ),
                None,
            ),
            (_named_collection(_UNRESOLVED_DECLARATIONS["esri-code"][0]), None),
        ],
        ids=[
            "crs84-urn-no-version",
            "crs84-urn",
            "named-collection-crs84",
            "link",
            "esri-code",
            "named-collection-esri-code",
        ],
    )
    @pytest.mark.parametrize("container", _CONTAINERS)
    async def test_a_reupload_reads_a_zip_member_as_the_bare_file(
        self, tmp_path, container, document, srid
    ):
        """WGS 84 by any listed name goes ahead as 4326; anything else asks."""
        path = _CONTAINERS[container](tmp_path, document)
        detect = partial(
            _detect_reupload_crs,
            str(path),
            None,
            {},
            record_type="vector_dataset",
            dataset_geometry_type="POINT",
        )

        if srid is None:
            with pytest.raises(ogr.MissingCrsError):
                await detect()
        else:
            _, effective_srid, _ = await detect()
            assert effective_srid == srid


@needs_gdal
@pytest.mark.anyio
async def test_a_geojson_source_is_refused_when_only_the_text_report_is_readable(
    tmp_path, monkeypatch
):
    """The text report names no CRS, so a GeoJSON source whose JSON report is
    unreadable fails the read rather than importing as WGS 84."""
    path = _geojson(
        tmp_path,
        _collection(before=f'"crs":{_UNRESOLVED_DECLARATIONS["esri-code"][0]},'),
    )
    real = asyncio.create_subprocess_exec

    async def json_report_unreadable(*argv, **kwargs):
        if "-json" in argv:
            return await real("printf", "not json", **kwargs)
        return await real(*argv, **kwargs)

    monkeypatch.setattr(ogr.asyncio, "create_subprocess_exec", json_report_unreadable)

    with pytest.raises(ogr.IngestionError):
        await ogr.run_ogrinfo(str(path))


def test_the_layer_check_reads_a_bounded_tail_however_many_members_precede(
    monkeypatch,
):
    """Each object opening at the root looks back over a bounded context, so
    a chunk full of root members costs time in proportion to its size."""
    contexts: list[int] = []
    real = geojson_crs._RootScan._is_layer

    def spy(self, context):
        contexts.append(len(context))
        return real(self, context)

    monkeypatch.setattr(geojson_crs._RootScan, "_is_layer", spy)
    members = ",".join(f'"k{n}":{{}}' for n in range(3000))
    document = ('{"crs":null,%s,"type":"FeatureCollection"}' % members).encode()

    scan = geojson_crs._RootScan(len(document), "roads")
    scan.feed(document)

    assert len(contexts) == 3000
    assert max(contexts) <= 2 * geojson_crs._HISTORY_BYTES


@needs_gdal
@pytest.mark.anyio
async def test_only_the_reported_layers_collection_decides_the_flag(tmp_path):
    """With two collections, the one ogrinfo reports is the one whose ``crs``
    counts."""
    document = (
        '{"wrap":{"type":"FeatureCollection","crs":%s,"features":[%s]},'
        '"x":{"type":"FeatureCollection","features":[%s]}}'
        % (_name("NAD83 / UTM zone 18N"), _FEATURE, _FEATURE)
    ).encode()
    path = _geojson(tmp_path, document)

    for layer, unresolved in (("wrap", True), ("x", None)):
        for info in (
            await ogr.run_ogrinfo(str(path), layer_name=layer),
            await ogr.run_ogrinfo_preview(str(path), layer_name=layer),
        ):
            assert info["layer_name"] == layer
            assert info.get("crs_unresolved") is unresolved


def test_a_layer_key_too_long_to_read_is_followed():
    """A key longer than the lookback can't be matched to the layer, so the
    object it names is followed rather than skipped."""
    key = "a" * 1100
    pad = '"pad":{"type":"FeatureCollection","features":[]},' + "".join(
        f'"m{n}":1,' for n in range(400)
    )
    document = (
        '{%s"%s":{"type":"FeatureCollection","crs":%s,"features":[]}}'
        % (pad, key, _LINK)
    ).encode()

    scan = geojson_crs._RootScan(len(document), key)
    for at in range(0, len(document), 3000):
        scan.feed(document[at : at + 3000])

    assert scan.answer() is True


def test_every_crs_member_of_the_layers_object_counts():
    """A WGS 84 repeat after a link in the layer's object doesn't cancel the
    link, so the import is refused rather than read in a CRS it may not mean."""
    document = (
        '{"wrap":{"type":"FeatureCollection","crs":%s,"crs":%s,"features":[]}}'
        % (_LINK, _name("EPSG:4326"))
    ).encode()

    scan = geojson_crs._RootScan(len(document), "wrap")
    scan.feed(document)

    assert scan.answer() is True
