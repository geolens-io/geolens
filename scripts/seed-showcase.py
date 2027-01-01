#!/usr/bin/env python3
"""Seed and update the GeoLens showcase maps and catalog samples.

The default seed builds seven public maps, their source datasets, themed
collections, and a private embed demo. ``--showcase-121`` also builds City in
Shade, a real COPC sample, and a real 3D Tiles sample. GeoLens serves the 3D
assets to external clients. Their dataset pages draw them; the map builder
does not layer them.

On an instance with the source maps and datasets, ``--story-and-dashboard``
sets attribute titles and value labels, updates the earthquake and skyline
dashboards, and publishes the hurricane and skyline stories. It also publishes
New York, From Orbit to the Street Tree if all its inputs are available.
The seeder can overwrite story drafts and dashboard settings and make private
stories and dashboard maps public. A full seed with ``--expected-state``
skips the story and dashboard builders. Its styling pass can still change
the camera or layer style on the earthquake dashboard.

Existing showcase maps are updated in place through the metadata and styling
passes. Pinned maps, dataset titles, and share links must survive updates.
Run ``showcase-121-state.py snapshot`` first and pass ``--expected-state`` when
upgrading a populated instance. Do not use force or prune flags in that flow.

The USGS earthquake feed is a refreshed snapshot, not a streaming layer.
Check its source status before claiming it is current. Fixed Sentinel-2
acquisitions are referenced remotely and are not a refresh cadence.

``prepare-showcase-canopy.sh`` and ``prepare-showcase-tiles3d.py`` build the
external artifacts that ``--showcase-121`` takes. The COPC file is a plain
download that the first seed needs as ``--copc-file`` and checks against
``COPC_SHA256``::

    curl -fL --retry 3 -o autzen-classified.copc.laz 'https://media.githubusercontent.com/media/PDAL/data/refs/heads/main/autzen/autzen-classified.copc.laz'

Pass ``--no-thumbnails`` with ``--expected-state``: the thumbnail backfill is
not captured by the snapshot, so ``showcase-121-state.py restore`` cannot undo
it. This script needs httpx.
"""

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import types
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

try:
    import httpx
except ImportError:
    print(
        "Missing required package. Install with:\n  pip install httpx", file=sys.stderr
    )
    sys.exit(1)

# A sibling module; a checkout or mount that lacks it still seeds everything else.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import seed_showcase_cambridge as cambridge  # noqa: E402
except ModuleNotFoundError as e:
    if e.name != "seed_showcase_cambridge":
        raise
    cambridge = None
    print(
        "The Cambridge section is unavailable: seed_showcase_cambridge.py is "
        "not beside this script.",
        file=sys.stderr,
    )
# Also named in seed_showcase_cambridge.COLLECTION_NAME; kept here so the prune
# report recognises it when the module is unavailable.
CAMBRIDGE_COLLECTION = "Cambridge, MA: a city's open data"
_CAMBRIDGE_UNAVAILABLE = "(missing: seed_showcase_cambridge.py is not beside the seeder)"

DEFAULT_BASE_URL = "http://localhost:8080"

CITY_SHADE_MAP = "City in Shade: Tree Cover Change, 2010-2017"
CITY_SHADE_SOURCE = "East Village Tree Canopy Change, 2010-2017 (source subset)"
CITY_SHADE_WINDOW = "Tompkins Square Canopy Study Window"
CITY_SHADE_RESULT = "Tree Canopy Change in the Tompkins Square Study Window"
CITY_SHADE_GEOJSON_SHA256 = "3cdb1bff4780691bfc70bb97c08a9f7fab607436ab7110c5c56b7dc1f70c8af4"
CITY_SHADE_WINDOW_RING = [
    [-73.9822, 40.7238],
    [-73.9768, 40.7238],
    [-73.9768, 40.7284],
    [-73.9822, 40.7284],
    [-73.9822, 40.7238],
]
COPC_TITLE = "Autzen Stadium Classified Point Cloud (COPC)"
COPC_SHA256 = "db2d56cdfa058bffccdc5d6019dae2fc9c6a551df10a5523c06c76a3e25a27fa"
TILES3D_TITLE = "Amsterdam Canal Buildings (3DBAG 3D Tiles)"
TILES3D_SHA256 = "1a28963acccdd764cae8f3fd0553df68971c9255bdbfe58efb5e7a68792b779b"
MATTERHORN_ROUTES_SHA256 = "fb331860d35ceb0c5a10520a64369b7e961205a4caa92099df6f8490d9b42a79"
MATTERHORN_PEAKS_SHA256 = "5ab03d3304e46bf1c6db649a9164c8324fcb1de49781ad012917682d5b02c3c0"

# --- public data sources -----------------------------------------------------

NYC_BUILDINGS = (
    "https://data.cityofnewyork.us/resource/5zhs-2jue.geojson"
    "?$where=height_roof>0 AND within_box(the_geom,40.770,-74.020,40.700,-73.965)"
    "&$limit=50000"
)
# MTA open data (NY State portal). Lines = one MultiLineString per service;
# stations carry ADA flags, structure type and served routes.
MTA_LINES = "https://data.ny.gov/resource/s692-irgq.geojson?$limit=60"
MTA_STATIONS = "https://data.ny.gov/resource/39hk-dx4f.geojson?$limit=600"
USDA_INCOME = (
    "https://gisportal.ers.usda.gov/server/rest/services/Rural_Atlas_Data/Income/"
    "MapServer/0/query?where=State%3D%27NY%27"
    "&outFields=County,State,Median_HH_Inc_ACS,PerCapitaInc"
    "&returnGeometry=true&outSR=4326&f=geojson"
)
# swissALTI3D regional extent for the Matterhorn 3D-terrain showcase.
# A larger DEM footprint moves the MapLibre 3D-terrain "pedestal" (the wall
# where the mesh drops to the -10000 m out-of-coverage void) off-screen so the
# camera can roam the massif. Tile count scales with area (~62 tiles here);
# each ~1 km tile is a separate download + ingest job.
SWISSALTI_BBOX = "7.61,45.94,7.72,46.01"
SWISSALTI_STAC = (
    "https://data.geo.admin.ch/api/stac/v1/collections/"
    f"ch.swisstopo.swissalti3d/items?bbox={SWISSALTI_BBOX}&limit=100"
)
SWISSALTI_MOSAIC_TITLE = "swissALTI3D Matterhorn DEM (2m mosaic)"
SWISSALTI_TILE_PREFIX = "swissALTI3D 2m "
# swissALTI3D stops at the Swiss border, just south of the summit; GLO-30 fills
# the same box under the Swiss tiles (past 46 N, so two GLO-30 tiles). Before
# 1.30.1 a mosaic of several files got no overview of its own and low-zoom tiles
# read the whole 2 m grid; a 35 km box crashed a 1 GB TiTiler on such a server.
COPERNICUS_FILL_BBOX = tuple(SWISSALTI_BBOX.split(","))
COPERNICUS_DEM_TILES = tuple(
    "https://copernicus-dem-30m.s3.amazonaws.com/"
    f"Copernicus_DSM_COG_10_{lat}_00_E007_00_DEM/"
    f"Copernicus_DSM_COG_10_{lat}_00_E007_00_DEM.tif"
    for lat in ("N45", "N46")
)
COPERNICUS_FILL_TITLE = "Copernicus GLO-30 DEM around the Matterhorn"
MATTERHORN_TERRAIN_TITLE = "Matterhorn DEM (swissALTI3D and Copernicus GLO-30)"
# The notice the GLO-30 licence requires for adapted data, and the liability
# sentence it requires in any notice that distributes it.
COPERNICUS_DEM_NOTICE = (
    "produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and © Airbus "
    "Defence and Space GmbH 2014-2018 provided under COPERNICUS by the European "
    "Union and ESA; all rights reserved"
)
COPERNICUS_DEM_LIABILITY = (
    "The organisations in charge of the Copernicus programme by law or by "
    "delegation do not incur any liability for any use of the Copernicus "
    "WorldDEM-30."
)
MATTERHORN_RELIEF_LAYER = "Terrain relief"
# A stalled read of the remote tiles fails instead of hanging the seed.
_GDAL_FETCH_ENV = {
    "GDAL_HTTP_CONNECTTIMEOUT": "30",
    "GDAL_HTTP_TIMEOUT": "120",
    "GDAL_HTTP_MAX_RETRY": "3",
    "GDAL_HTTP_RETRY_DELAY": "5",
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
}
# USGS "Recent Earthquakes" ArcGIS MapServer, layer 0 = "M2.5+ Recent
# Earthquakes" (rolling 30-day window, ~2,300 features, OID field OBJECTID;
# public domain). Bound as a LIVE SERVICE rather than downloaded, so the demo
# refreshes through the server instead of being re-uploaded.
#
# M2.5+ and not M4.5+ deliberately: the connector has no server-side filter
# (where=1=1 is hardcoded), so the choice is this whole layer or none of it.
# The wider feed is the better demo anyway - ~2,300 points instead of ~500 give
# the heatmap and the graduated circles something to actually show.
USGS_QUAKES_SERVICE = (
    "https://earthquake.usgs.gov/arcgis/rest/services/eq/Recent_Earthquakes/MapServer/0"
)
# Natural Earth (public domain), pinned tag v5.1.2 for reproducibility.
NE_BASE = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/"
)
NE_COUNTRIES = NE_BASE + "ne_50m_admin_0_countries.geojson"
NE_PLACES = NE_BASE + "ne_50m_populated_places.geojson"
NE_ADMIN1 = NE_BASE + "ne_50m_admin_1_states_provinces.geojson"
# The 1:10m admin-1 file, and 1:50m is NOT a substitute for it here: at 1:50m
# Natural Earth subdivides only NINE large countries (Russia, the USA, India,
# Indonesia, China, Brazil, Canada, Australia, South Africa), so the Caribbean
# and Central America - the whole heart of hurricane alley - have no admin-1
# polygons at all. Verified against the pinned file: 294 features, 9 countries.
# The 1:10m file is a ~39 MB one-off download that filters to ~480 basin
# regions across 47 countries and ~3 MB ingested.
NE_ADMIN1_10M = NE_BASE + "ne_10m_admin_1_states_provinces.geojson"
NE_RIVERS = NE_BASE + "ne_50m_rivers_lake_centerlines.geojson"
NE_LAKES = NE_BASE + "ne_50m_lakes.geojson"
# PB2002 plate-boundary steps (Peter Bird 2003, via Hugo Ahlenius/Nordpil; the
# *steps* file - not boundaries - carries per-segment STEPCLASS + velocity).
PB2002_STEPS = (
    "https://raw.githubusercontent.com/fraxen/tectonicplates/master/GeoJSON/"
    "PB2002_steps.json"
)
# NOAA NCEI Significant Volcanic Eruptions (4360 BC-present; US-gov public
# domain - deliberately used INSTEAD of Smithsonian GVP's WFS, whose terms of
# use are non-commercial). Paginated JSON API, 200 items/page.
NCEI_VOLCANOES = (
    "https://www.ngdc.noaa.gov/hazel/hazard-service/api/v1/volcanoes"
    "?itemsPerPage=200&page={page}"
)
# NOAA NHC HURDAT2 Atlantic best-track database (plain text, public domain),
# now through the 2025 season. The filename embeds the release date - update it
# when NHC cuts a new revision, and note that NHC changed the suffix format
# from MMDDYY (040425) to MMDDYYYY (02272026) with this release, so a script
# that pattern-matched the old six-digit form will not find the new file.
# A bump here only reaches an existing instance through --refresh-hurdat2:
# a plain seed reuses both track datasets by title and never re-downloads.
HURDAT2_ATLANTIC = "https://www.nhc.noaa.gov/data/hurdat/hurdat2-1851-2025-02272026.txt"
# Atlantic hurricane basin coastline window (W, S, E, N) for the exposure map's
# admin polygons: Gulf of Mexico, Caribbean, Bahamas, the US/Canadian eastern
# seaboard, Bermuda and the northern coast of South America. Cut from the
# Natural Earth admin-1 file rather than downloaded separately - it is the same
# pinned public-domain source the catalog datasets use. Deliberately generous:
# it only bounds what is OFFERED to the intersect, and the intersect itself
# decides what is actually coastal by keeping the regions a storm corridor
# reaches. An inland province in range that no major storm touched simply does
# not survive.
ATLANTIC_BASIN_BBOX = (-105.0, 5.0, -40.0, 50.0)
# 100 km, the analysis API's MAX_BUFFER_METERS exactly. Wide enough that the
# damaging quadrant of a major hurricane reaches the coast in the buffer,
# narrow enough that the exposed regions stay a coastal ribbon.
EXPOSURE_BUFFER_METERS = 100_000
# NASA / Meteoritical Society meteorite landings. NOTE: the old Socrata
# endpoint (data.nasa.gov/resource/gh4g-9sfh) is DEAD; this is the current
# post-migration home.
METEORITES_CSV = (
    "https://data.nasa.gov/docs/legacy/meteorite_landings/Meteorite_Landings.csv"
)
# NOAA NCEI ETOPO 2022 global relief (60 arc-second, ice surface; ~466 MB
# GeoTIFF). Ingested via the manifest raster_cog path: the server downloads
# it during the manifest/apply REQUEST (no client upload), then converts to
# COG in the worker job.
ETOPO_2022 = (
    "https://www.ngdc.noaa.gov/mgg/global/relief/ETOPO2022/data/60s/"
    "60s_surface_elev_gtif/ETOPO_2022_v1_60s_N90W180_surface.tif"
)
# Element84 Earth Search STAC (sentinel-2-l2a true-color COGs, by reference).
SENTINEL_STAC = "https://earth-search.aws.element84.com/v1"
SENTINEL_BBOX = [-74.30, 40.55, -73.65, 41.00]  # NYC metro (W, S, E, N)
# geolens-examples' sentinelNYHarbor fixture names this scene by id. Without a
# pin, build_sentinel2 reselects MGRS tile T18TWL's newest low-cloud scene on
# every reseed and moves the fixture out from under it.
PINNED_HARBOR_SCENE_ID = "S2A_T18TWL_20260829T155705_L2A"

# Official MTA route colors (hardcoded - the service feed carries no colors).
MTA_ROUTE_COLORS = {
    "1": "#EE352E",
    "2": "#EE352E",
    "3": "#EE352E",
    "4": "#00933C",
    "5": "#00933C",
    "6": "#00933C",
    "7": "#B933AD",
    "A": "#0039A6",
    "C": "#0039A6",
    "E": "#0039A6",
    "B": "#FF6319",
    "D": "#FF6319",
    "F": "#FF6319",
    "M": "#FF6319",
    "G": "#6CBE45",
    "J": "#996633",
    "Z": "#996633",
    "L": "#A7A9AC",
    "N": "#FCCC0A",
    "Q": "#FCCC0A",
    "R": "#FCCC0A",
    "W": "#FCCC0A",
    # The feed's shuttles are SF/ST/SR (no bare "S" service exists) and the
    # Lexington express variant is "5 Peak" (verified against the live feed).
    "S": "#808183",
    "SF": "#808183",
    "ST": "#808183",
    "SR": "#808183",
    "5 Peak": "#00933C",
    "SIR": "#0078C6",
}

# --- first-generation showcase content replaced by this script ----------------
# `--prune` deletes these BY EXACT NAME/TITLE before seeding. Maps first (frees
# layer references), then datasets, then collections.

RETIRED_MAPS = [
    "Manhattan Skyline - Real Roof Heights",
    "New York Income by County",
    "World Airports",
    "Recent Earthquakes",
    "World Countries",
    "World Rivers",
    "Restless Earth - 30 Days of Quakes and the Cities Nearby",
    "The Matterhorn - swissALTI3D 3D Terrain",
    "Sentinel-2 True Color - NYC",
    "Private Embed Demo",
]
RETIRED_DATASETS = [
    "World Airports (large + medium, scheduled)",
    "World Rivers & Lake Centerlines (Natural Earth 10m)",
    "World Rivers - Casing",
    "World Populated Places (Natural Earth 1:50m)",
    "World Ports (Natural Earth 1:10m)",
    "World Lakes (Natural Earth 1:50m)",
    "States & Provinces (Admin-1, Natural Earth 1:50m)",
    "Matterhorn Route Casing",
    "Private Embed Demo - VIP Sites",
]
RETIRED_COLLECTIONS = ["Discover the World"]

# --- renamed showcase content -------------------------------------------------
# Titles and map names that CHANGED after instances were already seeded. Each
# pair is (current, legacy): every lookup tries the current name first and falls
# back to the legacy one, then renames what it found. One run migrates a live
# instance; every run after that finds the current name and does nothing.
#
# Renames are not cosmetic here. Both of these were claims that went false:
# the quakes feed became M2.5+ when it moved to the live USGS service, and
# "75 Years" stopped being true the moment the 2025 season landed. The new
# hurricane name carries no year count at all so it cannot rot again.

# The quakes dataset. Restless Earth draws it twice, as graduated circles and
# as a heat surface. The heat title names a retired second binding of the same
# service layer: repair_quake_layers moves its layers onto QUAKES_TITLE and
# deletes it, and the titles set keeps recognising it until then.
QUAKES_TITLE = "Recent Earthquakes (M2.5+, last 30 days)"
QUAKES_TITLE_LEGACY = "Recent Earthquakes (M4.5+, last 30 days)"
QUAKES_HEAT_LEGACY_TITLE = "Recent Earthquakes - Heatmap source"

HURRICANE_MAP = "Hurricane Alley: Major Atlantic Storms Since 1950"
HURRICANE_MAP_LEGACY = "Hurricane Alley - 75 Years of Major Atlantic Storms"

# Map names before the showcase settled on title case with a colon before a
# subtitle, as (current, legacy). Literals, because several current names are
# defined further down or in the Cambridge module.
LEGACY_MAP_NAMES = (
    (HURRICANE_MAP, HURRICANE_MAP_LEGACY),
    (HURRICANE_MAP, "Hurricane Alley - Major Atlantic Storms Since 1950"),
    ("Manhattan: A Century of Skyline", "Manhattan - A Century of Skyline"),
    (
        "New York From Orbit: Sentinel-2 by Reference",
        "New York From Orbit - Sentinel-2, by Reference",
    ),
    (
        "Earthquake Dashboard: USGS M2.5+ Snapshot",
        "Earthquake Dashboard - USGS M2.5+ Snapshot",
    ),
    (
        "Hurricane Exposure: Which Coasts the Major Storms Reach",
        "Hurricane Exposure - Which Coasts the Major Storms Reach",
    ),
    (
        "Cambridge Open Data: Street Trees From an ArcGIS Online Web Map",
        "Cambridge open data: street trees, from an ArcGIS Online web map",
    ),
    (
        "Cambridge Open Data: Parcels, Zoning and the Floodplain",
        "Cambridge open data: parcels, zoning and the floodplain",
    ),
    (
        "Cambridge Open Data: Street Tree Operations",
        "Cambridge open data: street tree operations",
    ),
    (
        "Cambridge Open Data: Land and Zoning in Numbers",
        "Cambridge open data: land and zoning in numbers",
    ),
)

STORY_TITLE = "Where the Atlantic's Major Hurricanes Go"
SKYLINE_MAP = "Manhattan: A Century of Skyline"
SKYLINE_BUILDINGS_TITLE = "Manhattan Building Heights"
SKYLINE_STORY_TITLE = "A Century of Manhattan's Skyline"
SKYLINE_DASHBOARD_MAP = "Manhattan Skyline Dashboard"
SKYLINE_DASHBOARD_DESCRIPTION = (
    "Pan and zoom to a block and the panel follows: how many buildings are in "
    "view, how the tallest roof compares with the Empire State Building, and "
    "how the buildings split by era. Click an era to filter the map. Source: "
    "NYC Open Data."
)
_LOC_CDN = "https://cdn.loc.gov/service/pnp/fsa/8b16000/8b16200/"
_LOC_CREDIT = "Library of Congress, Prints & Photographs Division, FSA/OWI Collection"
# The story's gallery, in reading order. Each file is pinned by SHA-256, and all
# are marked "No known restrictions" by the Library of Congress. The credit
# line is shared, so it is written once in the chapter text, not in each caption.
SKYLINE_PHOTOS = [
    {
        "filename": "skyline-8b16269.jpg",
        "url": _LOC_CDN + "8b16269v.jpg",
        "sha256": "42696910409373efc0b2f5c6a1b4db8336c201cec38e1465b37e1756f776b844",
        "alt": "Black-and-white photograph of Midtown Manhattan in haze, with a "
        "slender tower topped by a mast at left and the flank of a larger "
        "tower at right.",
        "caption": "Midtown Manhattan, December 1941 (LC-DIG-fsa-8b16269).",
    },
    {
        "filename": "skyline-8b16273.jpg",
        "url": _LOC_CDN + "8b16273v.jpg",
        "sha256": "2f086b2587331c8d8dd66ac2e99c88608b80c2d647178cb2cbacabeb2d0a52c7",
        "alt": "Black-and-white photograph looking over Midtown Manhattan "
        "rooftops, with hotel signs painted on the walls of older buildings, "
        "water towers, and a tall tower rising in the haze at upper left.",
        "caption": "Midtown rooftops, December 1941 (LC-USF34-024554-D).",
    },
    {
        "filename": "skyline-8b16284.jpg",
        "url": _LOC_CDN + "8b16284v.jpg",
        "sha256": "70413a512535ddf85b4e5aa08f763ff82844112a663684f4b52fae8689b13bb8",
        "alt": "Black-and-white photograph of Midtown Manhattan towers in haze, "
        "with a spired tower and a pyramid-roofed tower in the middle and a "
        "flag flying at upper right.",
        "caption": "Towers of Midtown, December 1941 (LC-DIG-fsa-8b16284).",
    },
]
HURRICANE_PHOTO = {
    "filename": "hurricane-ian-iss067e382116.jpg",
    "url": "https://images-assets.nasa.gov/image/iss067e382116/"
    "iss067e382116~large.jpg",
    "sha256": "7cfb480cae7ed99e6bcb46884865ab560af30c0987de0b4ecd536a7eec34f1a1",
    "alt": "The white spiral of Hurricane Ian seen from orbit, its eye near the "
    "center of the cloud shield, with the dark edge of space above and a robotic "
    "arm of the space station at right.",
    "caption": "Hurricane Ian approaching the west coast of Florida as a "
    "Category 4 storm, 28 September 2022, photographed from the International "
    "Space Station. NASA, image iss067e382116.",
}
# west, south, east, north
SKYLINE_FIDI_BBOX = [-74.020, 40.700, -73.995, 40.718]
SKYLINE_MIDTOWN_BBOX = [-73.995, 40.740, -73.960, 40.765]
SKYLINE_57TH_BBOX = [-73.992, 40.760, -73.968, 40.772]
# Chapter cameras sit on the buildings each chapter names: the Woolworth
# Building, the Empire State and Chrysler buildings, and the towers around
# 432 Park Avenue and Central Park Tower. Pitch stays at 60 or below, the
# most a map is guaranteed to allow.
SKYLINE_CAMERAS = {
    "overview": {"center": [-73.985, 40.736], "zoom": 13.0, "pitch": 55, "bearing": -30},
    "downtown": {
        "center": [-74.0083, 40.7124],
        "zoom": 15.6,
        "pitch": 55,
        "bearing": 160,
    },
    "midtown": {
        "center": [-73.9806, 40.750],
        "zoom": 15.5,
        "pitch": 60,
        "bearing": -23,
    },
    "supertalls": {
        "center": [-73.9764, 40.7636],
        "zoom": 15.4,
        "pitch": 60,
        "bearing": 15,
    },
    "method": {"center": [-73.99, 40.735], "zoom": 13.6, "pitch": 40, "bearing": 0},
    "dashboard": {"center": [-74.0, 40.718], "zoom": 14.2, "pitch": 55, "bearing": -20},
}
ORBIT_MAP = "New York From Orbit: Sentinel-2 by Reference"
STATES_TITLE = "States & Provinces of Nine Large Countries (Natural Earth 1:50m)"
STATES_TITLE_LEGACY = "World States & Provinces (Natural Earth 1:50m)"
# The 1:50m admin-1 file subdivides nine countries only (verified against the
# pinned v5.1.2 file: 294 features), so the title names that coverage.
INCOME_SUMMARY = (
    "Median household income (2017-21 ACS) for all 62 NY counties. Source: "
    "USDA ERS Atlas of Rural and Small-Town America, built from US Census "
    "Bureau American Community Survey 2017-21 estimates."
)
STATES_SUMMARY = (
    "First-order states and provinces of the nine countries Natural Earth "
    "subdivides at 1:50m: the United States, Canada, Russia, China, India, "
    "Brazil, Australia, Indonesia and South Africa (294 features). Smaller "
    "countries have no admin-1 polygons at this scale. Natural Earth data is "
    "public domain."
)
# Louisiana, Florida's Gulf and Atlantic coasts and Quintana Roo, which the
# chapter names, fit a phone-size map at this zoom.
HURRICANE_COASTS_CAMERA = {
    "center": [-86.5, 24.2],
    "zoom": 3.9,
    "bearing": 0,
    "pitch": 0,
}
NYC_STORY_TITLE = "New York, From Orbit to the Street Tree"
NYC_STORY_SUMMARY = (
    "From Sentinel-2 imagery of the whole city to Manhattan's skyline, its "
    "subway, and the trees of one East Village park."
)
DASHBOARD_MAP = "Earthquake Dashboard: USGS M2.5+ Snapshot"
# The legend titles a size or colour class by the stored column's label, and
# falls back to the raw column name ("Size: mag") when the style names no
# column or none of the layer's own.
DASHBOARD_QUAKE_EDGES = [5.0, 6.0, 7.0]
DASHBOARD_QUAKE_COLORS = ["#fecc5c", "#fd8d3c", "#f03b20", "#bd0026"]
DASHBOARD_QUAKE_STYLE = {
    "mode": "graduated",
    "column": "mag",
    "ramp": "YlOrRd",
    "target": "radius",
    "method": "manual",
    "breaks": DASHBOARD_QUAKE_EDGES,
    "sizes": [3, 5, 8, 12],
    "colors": DASHBOARD_QUAKE_COLORS,
    "sizeLabel": "Magnitude",
}
VOLCANO_SIZE_STYLE = {
    "mode": "graduated",
    "column": "vei",
    "ramp": "YlOrRd",
    "target": "radius",
    "method": "manual",
    "breaks": [5, 6, 7],
    "sizes": [3.2, 4.5, 6.5, 9],
    "sizeLabel": "Explosivity (VEI)",
}
# The earthquake dashboard's camera: the Pacific rim sits left of the panel.
DASHBOARD_CAMERA = {"center_lng": 170, "center_lat": 15, "zoom": 1.4}
DASHBOARD_MAP_DESCRIPTION = (
    "Pan and zoom to any region and the panel follows: the quakes in view, the "
    "strongest against the damaging-quake threshold, the busiest weeks and the "
    "strongest events. Click a bar or pick a network to filter the map. The "
    "layer is a refreshed snapshot of the 30-day USGS service, not a live "
    "stream; the dataset page shows when it was last refreshed."
)
# Widget, chapter and block ids are derived rather than random so a rerun
# writes the same document instead of replacing every id.
_SEED_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://getgeolens.com/showcase-seed")

# The two HURDAT2 track datasets. Titles are stable (neither carries a year
# count), but --refresh-hurdat2 resolves both by title, so they are named once.
HURDAT2_TRACKS_TITLE = "Atlantic Hurricane Tracks (HURDAT2, majors since 1950)"
HURDAT2_LEGS_TITLE = "Major Hurricane Tracks (Cat 3+ legs, one per storm)"
HURDAT2_LEGS_SUMMARY = (
    "Every Atlantic hurricane since 1950 that reached Category 3, reduced "
    "to the legs where it was Category 3 or stronger and merged into one "
    "track per storm. Peak wind, peak category and landfall flag per "
    "storm. Source: NOAA NHC HURDAT2 (public domain)."
)
EXPOSURE_SUMMARY = (
    "The coastal footprint of every Atlantic basin region reached by a "
    "major hurricane since 1950, with source_count holding the number of "
    "distinct Category 3+ storms that reached it. Computed in GeoLens by "
    "dissolving the region-by-storm intersections back to one feature per "
    "region."
)

# --- map descriptions that must survive a rename or a re-seed ------------------
# A map description is written at CREATE time and never again, so a builder that
# skips an existing map leaves whatever text was there when the instance was
# first seeded. Restless Earth's said M4.5+ and a downloaded feed, both of which
# stopped being true when the quakes moved to the live M2.5+ service - and this
# text is what the catalog and any shared-map view show. Defined here so the
# builder and the migration pass write the same words.
MAP_DESCRIPTIONS: dict[str, str] = {
    HURRICANE_MAP: (
        "Every Atlantic hurricane since 1950 that reached Category 3, drawn "
        "segment by segment: tracks warm from blue tropical storm to magenta "
        "Category 5 as each storm intensifies, arrows show direction of "
        "motion, and the width follows wind speed. Find Katrina (2005), "
        "Andrew (1992), Maria (2017) and Ian (2022) - or ask AI: which season "
        "had the most Category 5 segments? How many majors made landfall? "
        "Source: NOAA NHC HURDAT2."
    ),
    "Everything That Fell From the Sky": (
        "The ~32,000 located meteorites recorded through 2013, from "
        "gram-scale chondrites to the 60-tonne Hoba iron. Clusters split "
        "apart as you zoom; amber dots were seen falling, gray ones found "
        "later - note the Antarctic collection-expedition stripes and the "
        "Saharan hot-desert clusters. Ask AI: the heaviest meteorite? The "
        "most common class? How many observed falls since 1950? Source: "
        "NASA / Meteoritical Society."
    ),
    "Restless Earth": (
        "Where do recent earthquakes align with plate boundaries? This map "
        "shows the last successfully refreshed snapshot of the USGS M2.5+ "
        "30-day service, significant volcanic eruptions, PB2002 plate "
        "boundaries, and ETOPO 2022 relief. Check the earthquake dataset's "
        "Source panel for its actual refresh time before treating it as current. "
        "Click a quake to inspect its magnitude, depth, and source record."
    ),
    CITY_SHADE_MAP: (
        "Where did tree canopy appear or disappear between 2010 and 2017? "
        "This historical NYC canopy-change sample covers a bounded East Village "
        "area. The colored polygons were clipped in GeoLens to the rectangular "
        "Tompkins Square study window; turn on the source layer to inspect the "
        "larger subset. Click a polygon for its gain, loss, or no-change class. "
        "The data does not measure current shade or temperature."
    ),
    "Manhattan: A Century of Skyline": (
        "How did Manhattan's building eras shape its skyline? Roof height sets "
        "the 3D form and construction year sets the color. Start with the older "
        "blocks, then click a building to compare its surveyed height and year. "
        "The subway and accessible stations provide street context."
    ),
    "The Matterhorn in 3D": (
        "How do climbing routes cross the Matterhorn's terrain? Tilt and rotate "
        "the 3D relief, then open a peak or route. The elevation surface is a "
        "VRT mosaic of swissALTI3D 2 m tiles from swisstopo. South of the "
        "Swiss border, just past the summit, it is the coarser 30 m Copernicus "
        "GLO-30 model. The routes and peak labels come from OpenStreetMap. See "
        "the DEM dataset page for its sources and access options."
    ),
    "Hurricane Exposure: Which Coasts the Major Storms Reach": (
        "Which Atlantic coastal regions lie within 100 km of historical major "
        "hurricane tracks? GeoLens buffered Category 3+ HURDAT2 storm legs "
        "since 1950, intersected them with Natural Earth regions, then "
        "dissolved by region. Click a colored region and open its dataset "
        "provenance. The corridor is a screening measure, not a damage or "
        "future-risk forecast. Turn on the input tracks to inspect the source."
    ),
    "New York From Orbit: Sentinel-2 by Reference": (
        "Compare dated Sentinel-2 true-color acquisitions around New York. "
        "Toggle scenes to see their different coverage and clouds. GeoLens "
        "catalogs these fixed acquisitions by remote COG reference and reads "
        "them from S3 at view time; their dates are not a live update cadence."
    ),
}

MATTERHORN_CAMERA = {
    "center_lng": 7.660389,
    "center_lat": 45.980888,
    "zoom": 12.819672,
    "pitch": 60,
    "bearing": -150,
}

MAP_VIEW_FIXES = {
    "Manhattan: A Century of Skyline": {
        "expected": {"center_lng": -73.978, "center_lat": 40.753, "zoom": 15.0},
        "wanted": {"center_lng": -73.980, "center_lat": 40.754, "zoom": 14.4},
    },
    "New York From Orbit: Sentinel-2 by Reference": {
        "expected": {"center_lng": -73.97, "center_lat": 40.72, "zoom": 10.2},
        "wanted": {"center_lng": -74.015, "center_lat": 40.725, "zoom": 11.1},
    },
    CITY_SHADE_MAP: {
        "expected": {"center_lng": -73.9795, "center_lat": 40.7261, "zoom": 15.4},
        "wanted": {"center_lng": -73.9795, "center_lat": 40.7261, "zoom": 15.9},
    },
    DASHBOARD_MAP: {
        "expected": {"center_lng": 0, "center_lat": 20, "zoom": 1.4},
        "wanted": DASHBOARD_CAMERA,
    },
    # Either baseline moves: a map saved without a camera (null centre and
    # zoom, default pitch and bearing), or the closer, steeper view new maps
    # were given before this one.
    "The Matterhorn in 3D": {
        "expected": (
            {
                "center_lng": None,
                "center_lat": None,
                "zoom": None,
                "pitch": 0,
                "bearing": 0,
            },
            {
                "center_lng": 7.6586,
                "center_lat": 45.9750,
                "zoom": 14.0,
                "pitch": 66,
                "bearing": -150,
            },
        ),
        "wanted": MATTERHORN_CAMERA,
    },
}


def _view_baselines(fix: dict) -> tuple[dict, ...]:
    """The cameras a MAP_VIEW_FIXES entry moves to its wanted one."""
    expected = fix["expected"]
    return expected if isinstance(expected, tuple) else (expected,)

# Dataset summary for the quake binding. Written by exactly ONE thing,
# the origin-gated enrichment pass, and never at creation - a summary describing
# a live service must not exist before the binding does. A fresh dataset is
# committed with _SERVICE_STUB_SUMMARY, which claims nothing, and this arrives
# once origin proves the conversion landed. That also repairs an instance seeded
# before the service conversion, which would otherwise keep telling visitors
# this is an M4.5+ download forever.
QUAKE_SUMMARIES: dict[str, str] = {
    QUAKES_TITLE: (
        "The last successfully refreshed snapshot of USGS earthquakes of "
        "magnitude 2.5 and above in its rolling 30-day service window. Check "
        "the Source panel for the actual refresh time. Fields include magnitude, "
        "depth, felt reports, tsunami flag, and USGS significance."
    ),
}

# --- the quake layers' service vocabulary --------------------------------------
# Defined once because TWO places write them: build_restless_earth when it
# creates the map, and the styling pass when it repairs a map that already
# exists. An instance seeded before the service conversion carries layers whose
# popup still lists depth_km and time_utc - columns the service does not have
# and a refresh will never bring back - so the stored styles have to be
# migrated, not just written correctly for new maps. Two copies of these values
# would drift the moment one was edited.
QUAKE_POPUP_FIELDS = [
    "depth_num",
    "event_time_utc_date_fmt",
    "felt",
    "tsunami",
    "sig",
]
QUAKE_POPUP_CONFIG = {
    "enabled": True,
    "expression": "M{mag} - {place}",
    "visible_fields": QUAKE_POPUP_FIELDS,
}
CITY_LABEL_CONFIG = {
    "column": "name",
    "fontSize": 11,
    "minZoom": 5.5,
    "textColor": "#e2e8f0",
    "haloColor": "#0b0f14",
    "haloWidth": 1.6,
    "textAnchor": "top",
    "textOffset": [0, 0.5],
    "allowOverlap": False,
}
# Ramp from 2.5, the floor of the live service's feed. Starting higher would pin
# every quake in the 2.5-4 band (most of the ~2,300) to the same minimum weight,
# so the surface would grade by density alone instead of by magnitude.
QUAKE_HEATMAP_WEIGHT = [
    "interpolate",
    ["linear"],
    ["to-number", ["get", "mag"], 0],
    2.5,
    0.05,
    8,
    1,
]

# --- externally pinned content -------------------------------------------------
# These four are referenced from OUTSIDE this repo by UUID or by the table name
# their title derives (the subway lines dataset backs `data.nyc_subway_lines_mta`,
# the meteorites dataset backs `data.meteorite_landings_meteoritical_society`).
# A metadata PATCH is safe; a retitle, delete or re-ingest is NOT - it breaks the
# external reference silently. --prune-userdata hard-keeps them regardless of
# owner, and nothing here may be added to RETIRED_DATASETS.
#
# What the DATASET pin does not cover: --force still ingests a fresh copy under
# a NEW id (_get_or_ingest), because re-ingest is what --force means everywhere
# in this file. The examples use these titles and assets, so pruning or
# re-ingesting them breaks their connections.
PINNED_DATASET_TITLES = (
    "NYC Subway Lines (MTA)",
    "NYC Subway Stations (MTA)",
    # The Manhattan map's building layer; the examples draw it from the
    # saved style as data.manhattan_building_heights.
    SKYLINE_BUILDINGS_TITLE,
    "swissALTI3D Matterhorn DEM (2m mosaic)",
    "Meteorite Landings (Meteoritical Society)",
    f"Sentinel-2 TCI {PINNED_HARBOR_SCENE_ID}",
    COPC_TITLE,
    TILES3D_TITLE,
)

# Maps the examples address by an id THIS seeder minted, so the row itself
# has to survive - a map of the same name built beside it is not the same
# map. geolens-examples deep-links seven from its gallery (the Matterhorn, the
# New York orbit map, Manhattan and the four dashboard maps) and embeds
# Restless Earth by share token. Their ids change on a from-empty reseed; a
# seed run that builds or keeps these maps prints the current ones at the end.
#
# Building one of these again mints a fresh uuid and leaves the share tokens on
# the row they were minted against, so every such link keeps resolving to the
# OLD map while the seeder's later passes work on the new one - and nothing
# inside this repo can see that. So: --force KEEPS a pinned map that already
# exists (_keep_existing_map), --prune and --prune-userdata hard-keep it, and no
# path that keeps a map re-mints or revokes its share/embed tokens.
#
# --force-pinned lifts the pin, and only that. It does not replace the pinned
# row: the builder then behaves exactly as --force does for any other map, which
# for every builder except build_sentinel2 means create_map() beside the row that
# is already there (build_sentinel2 deletes the stale rows under the same name
# first, so there the old row and its links do go). The surviving row keeps the
# uuid and the share token the examples use until someone prunes or deletes
# it by hand. An operator who uses the flag therefore has to move the references
# in geolens-examples (ci/fixtures.json, index.html) onto the new ids, or keep
# the old row and let the new one sit beside it.
PINNED_MAP_NAMES = (
    "Restless Earth",
    "Manhattan: A Century of Skyline",
    "The Matterhorn in 3D",
    "New York From Orbit: Sentinel-2 by Reference",
    # The dashboard builders find their map by name and update it in place, so
    # they never reach _keep_existing_map; the pin keeps --prune and
    # --prune-userdata off these rows.
    DASHBOARD_MAP,
    SKYLINE_DASHBOARD_MAP,
    # Named in seed_showcase_cambridge (TREE_DASHBOARD, LAND_DASHBOARD), which
    # may be absent from a checkout; a test keeps the literals equal.
    "Cambridge Open Data: Land and Zoning in Numbers",
    "Cambridge Open Data: Street Tree Operations",
)
# Prune runs before any rename, possibly from another account, so a pinned map
# still under an old name has to be recognised by that name too.
PINNED_MAP_ALIASES = frozenset(PINNED_MAP_NAMES) | {
    legacy for name, legacy in LEGACY_MAP_NAMES if name in PINNED_MAP_NAMES
}

# The one pinned map geolens-examples embeds by share token rather than
# deep-linking by id; the other three normally have no share link at all, so
# only this one's is worth reading and flagging in the end-of-run summary.
PINNED_MAP_EMBEDDED_BY_TOKEN = "Restless Earth"

# Stories the examples link by id, one of them framed through
# /stories/{id}/embed. Each seed function finds its story by title and updates
# it in place, and nothing in this file deletes a story, so --force, --prune and
# --prune-userdata already leave the row and its id alone. The tuple states that
# as a contract (a test fails if a story delete appears), and the end-of-run
# summary prints the current ids. Only a from-empty reseed mints new ones.
# Cambridge's title is also seed_showcase_cambridge.STORY_TITLE.
PINNED_STORY_TITLES = (
    SKYLINE_STORY_TITLE,
    NYC_STORY_TITLE,
    STORY_TITLE,
    "Cambridge's Open Data in GeoLens",
)

# --- globe projection ---------------------------------------------------------
# The showcase maps whose story is GLOBAL, where Mercator actively misleads:
# plate boundaries and quake belts, the worldwide meteorite scatter, and storm
# tracks curving across an ocean basin. The regional maps (Manhattan, the
# Matterhorn, New York From Orbit) are deliberately absent - a globe buys a
# city or a massif nothing and costs the viewer a familiar frame.
#
# This is the ONE place the set is written down, and apply_globe_projection
# reads it after the builders run rather than each builder setting its own
# camera field. Builders skip a map that already exists, so a creation-time
# setting would never reach an instance that was seeded before this landed -
# which is every instance that matters, including the live demo.
GLOBE_PROJECTION_MAPS = (
    "Restless Earth",
    "Everything That Fell From the Sky",
    HURRICANE_MAP,
)


# --- API helpers -------------------------------------------------------------


class Api:
    def __init__(self, base_url: str, token: str):
        self.base = base_url.rstrip("/")
        self.client = httpx.Client(timeout=180.0, follow_redirects=True)
        self.h = {"Authorization": f"Bearer {token}"}
        # A job reports complete before its follow-ups clear the cached admin
        # dataset list, so a title created in this run can be missing from the
        # next listing. datasets_by_title reads these first.
        self.created: dict[str, str] = {}
        # This token's identity as the SERVER has it, not as it was typed on
        # the command line: the two lookups below scope to what this account
        # owns, and a login spelling that differs from the stored username
        # would match nothing - and "none of my content exists" is exactly what
        # makes every builder rebuild from scratch. Both keys are kept because
        # the two list endpoints expose different ones: datasets carry the
        # owner's uuid (created_by), maps only the display name
        # (created_by_username). Trailing slash required
        # (redirect_slashes=False).
        r = self.client.get(f"{self.base}/api/auth/me/", headers=self.h)
        r.raise_for_status()
        me = r.json()
        self.username = me["username"]
        self.user_id = me["id"]
        self.roles = me.get("roles") or []

    @classmethod
    def login(cls, base_url: str, username: str, password: str) -> "Api":
        # NOTE: login is form-encoded, not JSON.
        r = httpx.post(
            f"{base_url.rstrip('/')}/api/auth/login",
            data={"username": username, "password": password},
            timeout=60.0,
        )
        r.raise_for_status()
        return cls(base_url, r.json()["access_token"])

    def upload_geojson(self, name: str, data: bytes) -> str:
        files = {"file": (name, io.BytesIO(data), "application/geo+json")}
        r = self.client.post(
            f"{self.base}/api/ingest/upload", headers=self.h, files=files
        )
        r.raise_for_status()
        return r.json()["job_id"]

    def preview(self, job_id: str) -> dict:
        r = self.client.post(f"{self.base}/api/ingest/preview/{job_id}", headers=self.h)
        r.raise_for_status()
        return r.json()

    def commit(
        self,
        job_id: str,
        title: str,
        summary: str,
        srid: int = 4326,
        visibility: str = "public",
    ) -> None:
        r = self.client.post(
            f"{self.base}/api/ingest/commit/{job_id}",
            headers=self.h,
            json={
                "title": title,
                "summary": summary,
                "visibility": visibility,
                "srid_override": srid,
            },
        )
        r.raise_for_status()

    def poll(self, job_id: str, timeout: int = 300) -> dict:
        start = time.monotonic()
        while True:
            # Sixty-plus already-finished manifest jobs polled back to back trip
            # the per-second global rate limit; pacing keeps the burst under it.
            time.sleep(0.05)
            r = self.client.get(f"{self.base}/api/jobs/{job_id}", headers=self.h)
            r.raise_for_status()
            j = r.json()
            # Terminal status is "complete" (not "completed"). "cancelled" is
            # terminal too and is NOT a success: an analysis job loses its lease
            # if the worker dies, and without this the seeder waited out the
            # whole timeout for a job that had already stopped.
            if j.get("status") in ("complete", "failed", "cancelled"):
                if j["status"] != "complete":
                    raise RuntimeError(
                        f"job {job_id} {j['status']}: {j.get('error_message')}"
                    )
                return j
            if time.monotonic() - start > timeout:
                raise TimeoutError(f"job {job_id} did not finish in {timeout}s")
            time.sleep(2)

    def ingest_geojson(
        self,
        name: str,
        data: bytes,
        title: str,
        summary: str,
        visibility: str = "public",
        timeout: int = 300,
    ) -> str:
        job = self.upload_geojson(name, data)
        self.preview(job)
        self.commit(job, title, summary, visibility=visibility)
        return self._created(title, self.poll(job, timeout=timeout)["dataset_id"])

    def _created(self, title: str, dataset_id: str) -> str:
        self.created[title] = dataset_id
        return dataset_id

    def ingest_binary(
        self, path: str, kind: str | None, title: str, summary: str
    ) -> str:
        media_type = "application/zip" if kind == "tiles3d" else "application/octet-stream"
        with open(path, "rb") as stream:
            uploaded = self.client.post(
                f"{self.base}/api/ingest/upload",
                headers=self.h,
                files={"file": (Path(path).name, stream, media_type)},
                data={"kind": kind} if kind else None,
            )
        uploaded.raise_for_status()
        job_id = uploaded.json()["job_id"]
        self.preview(job_id)
        committed = self.client.post(
            f"{self.base}/api/ingest/commit/{job_id}",
            headers=self.h,
            json={"title": title, "summary": summary, "visibility": "public"},
        )
        committed.raise_for_status()
        return self._created(title, self.poll(job_id, timeout=900)["dataset_id"])

    def reupload_geojson(self, dataset_id: str, name: str, data: bytes) -> None:
        """Swap a dataset's data in place (upload -> preview -> commit -> poll).

        NOTE: on instances with a max_datasets_per_user override (the demo),
        reupload is quota-gated like upload - raise the quota first.
        """
        files = {"file": (name, io.BytesIO(data), "application/geo+json")}
        r = self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/reupload",
            headers=self.h,
            files=files,
        )
        r.raise_for_status()
        job = r.json()["job_id"]
        self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/reupload/{job}/preview",
            headers=self.h,
        ).raise_for_status()
        # No fingerprint: a replacement the server wants reviewed (an empty feed,
        # a destructive schema change) is held instead of published.
        self.reupload_commit(dataset_id, job)
        self.poll(job)

    def reupload_commit(
        self, dataset_id: str, job_id: str, review_fingerprint: str | None = None
    ) -> None:
        """Commit a staged reupload. Shared by the file and the service paths -
        both stage into the same job and swap through the same door.

        The server holds a run that has review reasons unless the commit echoes
        the preview's fingerprint. Only convert_to_service sends one, after it
        prints the schema diff."""
        body = {"review_fingerprint": review_fingerprint} if review_fingerprint else {}
        self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/reupload/{job_id}/commit",
            headers=self.h,
            json=body,
        ).raise_for_status()

    # --- live service bindings -------------------------------------------------

    def probe_service(self, url: str) -> dict:
        """Ask the server what a remote service exposes.

        Returns {service_type, url, layers[], selected_layer_id}. Two fields of
        the response are load-bearing downstream: `url` is NORMALIZED (probing
        .../MapServer/0 returns .../MapServer), and `selected_layer_id` echoes
        the layer number that was in the input URL. Send both back verbatim.
        """
        r = self.client.post(
            f"{self.base}/api/services/probe/", headers=self.h, json={"url": url}
        )
        r.raise_for_status()
        return r.json()

    def service_preview(self, body: dict) -> dict:
        """Stage a NEW dataset from a service layer; returns {job_id, ...}.

        Allows one dataset per owner, service and layer: a second import of the
        same layer is refused with 409 `duplicate_source` (see ingest_service).
        """
        r = self.client.post(
            f"{self.base}/api/services/preview/", headers=self.h, json=body
        )
        r.raise_for_status()
        return r.json()

    def service_reupload_preview(self, dataset_id: str, body: dict) -> dict:
        """Stage a service binding over an EXISTING dataset (same body shape as
        service_preview). Returns {job_id, schema_diff, ...}; the swap itself
        happens at reupload_commit and preserves the dataset id."""
        r = self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/reupload/service/preview",
            headers=self.h,
            json=body,
        )
        r.raise_for_status()
        return r.json()

    def refresh_dataset(self, dataset_id: str) -> dict:
        """Re-pull a dataset from its OWN stored origin binding.

        The body carries no source pointer by design - the server reads where
        the data comes from off the dataset, so this cannot re-point anything.
        Returns {run_id, job_id, origin_kind, trigger, ...}; the run is the
        durable history row the Source panel shows, the job is what to poll.
        """
        r = self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/refresh",
            headers=self.h,
            json={},
        )
        r.raise_for_status()
        return r.json()

    def create_map(self, name: str, description: str) -> str:
        r = self.client.post(
            f"{self.base}/api/maps",
            headers=self.h,
            json={"name": name, "description": description},
        )
        r.raise_for_status()
        return r.json()["id"]

    def list_maps(self) -> dict[str, str]:
        """This account's OWN maps, name -> id, newest-created match winning.

        A map name is not a key, and three separate things follow from that:

        * Keep the FIRST match and only maps this account created. `--force`
          creates a SECOND map with the same name rather than replacing the
          first, and an admin token sees every user's maps, so a plain
          name->id comprehension resolves to whichever duplicate the page
          happened to end on. That is the same rule datasets_by_title already
          applies to titles for the same reason - the maps side
          just never had a caller that MUTATED what it resolved. It does now:
          _map_exists would read a stranger's map as "already built", prune
          would delete it, and apply_globe_projection would project it while
          the real showcase map stayed Mercator.
        * Sort by created_at, not the endpoint's updated_at default. The
          default order is mutable - apply_globe_projection's own PUT bumps
          updated_at and reshuffles the list - so it cannot answer which
          duplicate is the one this seeder just made.
        * PAGINATE, exactly like list_own_datasets: a single limit=200 page
          silently hides a showcase map once an instance crosses 200 maps, and
          every caller reads that absence as "not built yet".
        """
        out: dict[str, str] = {}
        seen = 0
        while True:
            r = self.client.get(
                f"{self.base}/api/maps?limit=200&skip={seen}"
                "&sort_by=created_at&sort_dir=desc",
                headers=self.h,
            )
            r.raise_for_status()
            d = r.json()
            page = d.get("maps", d.get("items", []))
            for m in page:
                if m.get("created_by_username") == self.username:
                    out.setdefault(m["name"], m["id"])
            # Count ROWS SEEN, not entries kept - the owner filter drops rows,
            # so len(out) would stall the loop short of the last page.
            seen += len(page)
            total = d.get("total")
            if not page or total is None or seen >= total:
                return out

    def list_own_datasets(self) -> list[dict]:
        """This account's OWN datasets, PAGINATED.

        Paginated because this seeder alone creates ~85 datasets (62 DEM tiles
        + vectors + scenes), and a single limit=200 page would silently hide
        older titles once an instance crosses 200, breaking every title-based
        reuse/refresh path.

        Scoped to `created_by` for the same reason list_maps is scoped:
        a title is not a key, an admin token sees every
        user's datasets, and all three callers here MUTATE what they resolve.
        Unscoped, _get_or_analyze would publish and rewrite the summary of a
        stranger's same-titled dataset and then build the showcase chain on it,
        enrich_showcase_metadata would overwrite its license, and prune would
        delete it. Reusing someone else's dataset is not safe even read-only:
        they can make it private or delete it, and the public showcase map
        breaks with it.
        """
        out: list[dict] = []
        seen = 0
        while True:
            r = self.client.get(
                f"{self.base}/api/datasets?limit=200&skip={seen}", headers=self.h
            )
            r.raise_for_status()
            d = r.json()
            page = d.get("datasets", d.get("items", []))
            out.extend(x for x in page if x.get("created_by") == self.user_id)
            # Count ROWS SEEN, not rows kept - the owner filter drops rows, so
            # len(out) would end the loop before the last page.
            seen += len(page)
            total = d.get("total")
            if not page or total is None or seen >= total:
                return out

    def get_map(self, map_id: str) -> dict:
        r = self.client.get(f"{self.base}/api/maps/{map_id}", headers=self.h)
        r.raise_for_status()
        return r.json()

    def get_dataset(self, dataset_id: str) -> dict:
        r = self.client.get(f"{self.base}/api/datasets/{dataset_id}", headers=self.h)
        r.raise_for_status()
        return r.json()

    def set_view(self, map_id: str, **fields) -> None:
        # PUT (not PATCH); bearing must be within [-180, 180]. Omitted scalars
        # are left alone, but a basemap_config that IS sent is replaced whole -
        # see apply_globe_projection.
        r = self.client.put(
            f"{self.base}/api/maps/{map_id}", headers=self.h, json=fields
        )
        r.raise_for_status()

    def analysis_materialize(
        self, dataset_id: str, operation: str, title: str, timeout: int = 1800, **params
    ) -> str:
        """Run a provenance-tracked analysis operation; return the new dataset.

        Same async shape as an ingest - the POST returns a job handle and the
        derived dataset_id only shows up on the terminal job. Generous default
        timeout: analysis runs at a deliberately lower queue priority than
        uploads, so a busy instance can leave one queued for a while.
        """
        r = self.client.post(
            f"{self.base}/api/datasets/{dataset_id}/analysis/materialize/",
            headers=self.h,
            json={"operation": operation, "title": title, **params},
        )
        r.raise_for_status()
        job = self.poll(r.json()["job_id"], timeout=timeout)
        return self._created(title, job["dataset_id"])

    def update_layer(self, map_id: str, body: dict) -> None:
        r = self.client.patch(
            f"{self.base}/api/maps/{map_id}/layers",
            headers=self.h,
            json={"updated": [body]},
        )
        r.raise_for_status()

    def add_layer(self, map_id: str, body: dict) -> dict:
        r = self.client.post(
            f"{self.base}/api/maps/{map_id}/layers", headers=self.h, json=body
        )
        r.raise_for_status()
        return r.json()

    def replace_map_layers(
        self, map_id: str, layers: list[dict], expected_updated_at: str | None
    ) -> None:
        """Save *layers* as the map's complete layer list.

        A sent id updates that layer in place, so layer ids survive. A map
        changed since *expected_updated_at* is refused with 409 stale_write.
        """
        r = self.client.put(
            f"{self.base}/api/maps/{map_id}",
            headers=self.h,
            json={"layers": layers, "expected_updated_at": expected_updated_at},
        )
        r.raise_for_status()

    def map_embed_tokens(self, map_id: str) -> list[dict]:
        """The map's embed tokens with their scoped_dataset_ids; owner only."""
        r = self.client.get(
            f"{self.base}/api/maps/{map_id}/embed-tokens/", headers=self.h
        )
        r.raise_for_status()
        return r.json().get("tokens", [])

    def dataset_maps(self, dataset_id: str) -> list[dict]:
        """Every map with a layer over *dataset_id* that this account can see:
        all of them for an admin. Paginated like list_maps."""
        out: list[dict] = []
        while True:
            r = self.client.get(
                f"{self.base}/api/datasets/{dataset_id}/maps/"
                f"?limit=200&skip={len(out)}",
                headers=self.h,
            )
            r.raise_for_status()
            d = r.json()
            page = d.get("maps", [])
            out.extend(page)
            total = d.get("total")
            if not page or total is None or len(out) >= total:
                return out

    def patch_dataset(self, dataset_id: str, **fields) -> None:
        r = self.client.patch(
            f"{self.base}/api/datasets/{dataset_id}", headers=self.h, json=fields
        )
        r.raise_for_status()

    def dataset_record_id(self, dataset_id: str) -> str:
        # Keywords hang off the catalog RECORD, not the dataset, and the two ids
        # differ - resolve the parent record_id from the dataset detail.
        r = self.client.get(f"{self.base}/api/datasets/{dataset_id}", headers=self.h)
        r.raise_for_status()
        return r.json()["record_id"]

    def existing_keywords(self, record_id: str) -> set[str]:
        r = self.client.get(
            f"{self.base}/api/records/{record_id}/keywords/", headers=self.h
        )
        r.raise_for_status()
        return {k["keyword"] for k in r.json().get("keywords", [])}

    def add_keyword(self, record_id: str, keyword: str) -> None:
        # One keyword per POST (KeywordCreate); keyword_type "theme" matches the
        # ISO MD_KeywordTypeCode default for free-text subject tags.
        r = self.client.post(
            f"{self.base}/api/records/{record_id}/keywords/",
            headers=self.h,
            json={"keyword": keyword, "keyword_type": "theme"},
        )
        r.raise_for_status()

    def list_stories(self) -> dict[str, str]:
        """This account's OWN stories, title -> id, PAGINATED like list_maps."""
        out: dict[str, str] = {}
        seen = 0
        while True:
            r = self.client.get(
                f"{self.base}/api/stories/?owned_only=true&limit=200&skip={seen}",
                headers=self.h,
            )
            r.raise_for_status()
            d = r.json()
            page = d["stories"]
            for story in page:
                out.setdefault(story["title"], story["id"])
            seen += len(page)
            if not page or seen >= d["total"]:
                return out

    def create_story(self, title: str, summary: str) -> str:
        r = self.client.post(
            f"{self.base}/api/stories/",
            headers=self.h,
            json={"title": title, "summary": summary},
        )
        r.raise_for_status()
        return r.json()["id"]

    def upload_story_asset(
        self,
        story_id: str,
        filename: str,
        data: bytes,
        content_type: str = "image/jpeg",
    ) -> str:
        """Upload an image to the story; return its asset id."""
        r = self.client.post(
            f"{self.base}/api/stories/{story_id}/assets",
            headers=self.h,
            files={"file": (filename, data, content_type)},
        )
        r.raise_for_status()
        return r.json()["id"]

    def story_cover_asset(self, story_id: str) -> str | None:
        """The story's cover asset id, or None when it has none."""
        r = self.client.get(f"{self.base}/api/stories/{story_id}", headers=self.h)
        r.raise_for_status()
        return r.json().get("cover_asset_id")

    def map_thumbnail(self, map_id: str) -> tuple[bytes, str] | None:
        """The map's thumbnail bytes and content type, or None when it has none."""
        r = self.client.get(f"{self.base}/api/maps/{map_id}/thumbnail/", headers=self.h)
        kind = r.headers.get("content-type", "").split(";")[0].strip()
        if r.status_code != 200 or not kind.startswith("image/") or not r.content:
            return None
        return r.content, kind

    def raster_bounds(self, dataset_id: str) -> list[float] | None:
        """West, south, east, north of a raster dataset, as its tile token has them."""
        r = self.client.get(
            f"{self.base}/api/tiles/token/{dataset_id}/", headers=self.h
        )
        r.raise_for_status()
        return r.json().get("bounds")

    def raster_tile(self, dataset_id: str, z: int, x: int, y: int) -> bytes | None:
        """One rendered JPEG tile, or None when it falls outside the raster."""
        url = f"{self.base}/api/tiles/raster-proxy/{dataset_id}/{z}/{x}/{y}.jpg"
        for attempt in range(5):
            r = self.client.get(url, headers=self.h)
            if r.status_code != 429 or attempt == 4:
                break
            time.sleep(1.0)
        if r.status_code == 204:
            return None
        r.raise_for_status()
        return r.content

    def publish_story(
        self,
        story_id: str,
        title: str,
        summary: str,
        document: dict,
        cover_asset_id: str | None = None,
    ) -> None:
        """Replace the draft with *document*, make the story public, publish it."""
        r = self.client.get(f"{self.base}/api/stories/{story_id}/draft", headers=self.h)
        r.raise_for_status()
        r = self.client.put(
            f"{self.base}/api/stories/{story_id}/draft",
            headers=self.h,
            json={"revision": r.json()["revision"], "document": document},
        )
        r.raise_for_status()
        revision = r.json()["revision"]
        r = self.client.patch(
            f"{self.base}/api/stories/{story_id}",
            headers=self.h,
            json={
                "title": title,
                "summary": summary,
                "visibility": "public",
                **({"cover_asset_id": cover_asset_id} if cover_asset_id else {}),
            },
        )
        r.raise_for_status()
        r = self.client.post(
            f"{self.base}/api/stories/{story_id}/publish",
            headers=self.h,
            json={"revision": revision},
        )
        r.raise_for_status()

    def aggregate(self, dataset_id: str, **body) -> dict:
        """One exact aggregate over a dataset - the call the widgets make."""
        # The endpoint is rate limited per second, and a story's figures come
        # from back-to-back aggregates.
        for attempt in range(5):
            r = self.client.post(
                f"{self.base}/api/datasets/{dataset_id}/aggregate/",
                headers=self.h,
                json=body,
            )
            if r.status_code != 429 or attempt == 4:
                break
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:  # absent, or an HTTP date
                wait = 0.2
            time.sleep(min(max(wait, 0.2), 5.0))
        r.raise_for_status()
        return r.json()["result"]

    def rows(
        self, dataset_id: str, cql2: dict, sort: str, limit: int
    ) -> list[dict]:
        """The dataset rows matching a CQL2-JSON filter, highest *sort* first."""
        r = self.client.get(
            f"{self.base}/api/datasets/{dataset_id}/rows/",
            headers=self.h,
            params={
                "filter": json.dumps(cql2),
                "sort": sort,
                "order": "desc",
                "limit": limit,
            },
        )
        r.raise_for_status()
        return r.json()["rows"]

    def attributes(self, dataset_id: str) -> list[dict]:
        r = self.client.get(
            f"{self.base}/api/datasets/{dataset_id}/attributes/", headers=self.h
        )
        r.raise_for_status()
        return r.json()["attributes"]

    def set_attribute_title(self, dataset_id: str, attr_id: str, title: str) -> None:
        r = self.client.patch(
            f"{self.base}/api/datasets/{dataset_id}/attributes/{attr_id}/",
            headers=self.h,
            json={"title": title},
        )
        r.raise_for_status()

    def set_attribute_value_labels(
        self, dataset_id: str, attr_id: str, labels: dict[str, str]
    ) -> None:
        r = self.client.patch(
            f"{self.base}/api/datasets/{dataset_id}/attributes/{attr_id}/",
            headers=self.h,
            json={"value_labels": labels},
        )
        r.raise_for_status()

    def public_app_url(self) -> str:
        """The address readers open the app at, as share links use it.

        The seed may reach the API through localhost or an internal name, which
        a published link must not carry. Falls back to the API base when the
        deployment has no public app URL configured.
        """
        r = self.client.get(f"{self.base}/api/settings/tile-config/", headers=self.h)
        r.raise_for_status()
        return (r.json().get("public_app_url") or self.base).rstrip("/")

    def story_document(self, story_id: str) -> dict:
        """The story's current draft document."""
        r = self.client.get(f"{self.base}/api/stories/{story_id}/draft", headers=self.h)
        r.raise_for_status()
        return r.json()["document"]

    def delete_map(self, map_id: str) -> None:
        r = self.client.delete(f"{self.base}/api/maps/{map_id}", headers=self.h)
        r.raise_for_status()

    def delete_layer(self, map_id: str, layer_id: str) -> None:
        r = self.client.delete(
            f"{self.base}/api/maps/{map_id}/layers/{layer_id}", headers=self.h
        )
        r.raise_for_status()

    def map_share_token(self, map_id: str) -> dict | None:
        """The active share token for *map_id*, via the endpoint the Share
        dialog reads - null if the map has none."""
        r = self.client.get(f"{self.base}/api/maps/{map_id}/share/", headers=self.h)
        r.raise_for_status()
        return r.json()

    def list_all_maps(self) -> list[dict]:
        """EVERY map on the instance, not just this account's - the prune report
        exists to find what other people left behind. Paginated for the same
        reason list_maps is; see there."""
        out: list[dict] = []
        seen = 0
        while True:
            r = self.client.get(
                f"{self.base}/api/maps?limit=200&skip={seen}"
                "&sort_by=created_at&sort_dir=desc",
                headers=self.h,
            )
            r.raise_for_status()
            d = r.json()
            page = d.get("maps", d.get("items", []))
            out.extend(page)
            seen += len(page)
            total = d.get("total")
            if not page or total is None or seen >= total:
                return out

    def list_all_datasets(self) -> list[dict]:
        """EVERY dataset on the instance. Same rationale as list_all_maps."""
        out: list[dict] = []
        seen = 0
        while True:
            r = self.client.get(
                f"{self.base}/api/datasets?limit=200&skip={seen}", headers=self.h
            )
            r.raise_for_status()
            d = r.json()
            page = d.get("datasets", d.get("items", []))
            out.extend(page)
            seen += len(page)
            total = d.get("total")
            if not page or total is None or seen >= total:
                return out

    def delete_dataset(self, dataset_id: str, title: str) -> None:
        # DELETE requires the exact title as a confirmation body.
        r = self.client.request(
            "DELETE",
            f"{self.base}/api/datasets/{dataset_id}",
            headers=self.h,
            json={"confirm_title": title},
        )
        r.raise_for_status()

    def delete_collection(self, collection_id: str) -> None:
        r = self.client.delete(
            f"{self.base}/api/catalog/collections/{collection_id}", headers=self.h
        )
        r.raise_for_status()

    def visibility_check(self, map_id: str) -> dict:
        r = self.client.get(
            f"{self.base}/api/maps/{map_id}/visibility-check/", headers=self.h
        )
        r.raise_for_status()
        return r.json()

    def manifest_apply(self, manifest: dict) -> list:
        # The manifest endpoint downloads each remote source INSIDE this
        # request (staging happens before the response, not in the worker),
        # so a 466 MB ETOPO pull or 62 sequential DEM tiles must fit in the
        # HTTP timeout - give it a long one.
        r = self.client.post(
            f"{self.base}/api/ingest/manifest/apply",
            headers=self.h,
            json=manifest,
            timeout=httpx.Timeout(2400.0, connect=30.0),
        )
        r.raise_for_status()
        return r.json().get("results", [])

    def vrt_create(self, source_ids: list, title: str, summary: str) -> str:
        r = self.client.post(
            f"{self.base}/api/ingest/vrt/create",
            headers=self.h,
            json={
                "source_dataset_ids": source_ids,
                "vrt_type": "mosaic",
                "resolution_strategy": "finest",
                "title": title,
                "summary": summary,
                "visibility": "public",
            },
        )
        r.raise_for_status()
        return r.json()["job_id"]

    def datasets_by_title(self) -> dict[str, str]:
        """This account's own datasets, title -> id, newest match winning.

        /api/datasets orders newest-first and titles are NOT unique
        - a --force reseed creates fresh datasets alongside same-titled
        predecessors. Keep the FIRST (newest) match so lookups resolve to the
        freshly created dataset, not a stale duplicate.

        Ownership scoping comes from list_own_datasets - see there for why a
        stranger's same-titled dataset must not resolve here.
        """
        out = dict(self.created)
        for x in self.list_own_datasets():
            out.setdefault(x["title"], x["id"])
        return out

    def dataset_detail(self, dataset_id: str) -> dict:
        r = self.client.get(f"{self.base}/api/datasets/{dataset_id}", headers=self.h)
        r.raise_for_status()
        return r.json()

    def dataset_columns(self, dataset_id: str) -> set:
        """Column names of a dataset (from the detail endpoint's column_info)."""
        return {
            c["name"]
            for c in (self.dataset_detail(dataset_id).get("column_info") or [])
        }

    def dataset_feature_count(self, dataset_id: str) -> int | None:
        return self.dataset_detail(dataset_id).get("feature_count")

    def dataset_origin(self, dataset_id: str) -> str | None:
        """How the data entered the catalog: upload | postgis | service | stac |
        created. Computed server-side from source_format + record_type, not
        stored, and null for collections and VRTs."""
        return self.dataset_detail(dataset_id).get("origin")

    def list_collections(self) -> list[dict]:
        out: list[dict] = []
        while True:
            # Trailing slash required (redirect_slashes=False).
            r = self.client.get(
                f"{self.base}/api/catalog/collections/?limit=200&skip={len(out)}",
                headers=self.h,
            )
            r.raise_for_status()
            page = r.json()
            out.extend(page.get("collections", []))
            if not page.get("collections") or len(out) >= page.get("total", 0):
                return out

    def collections_by_name(self) -> dict[str, str]:
        """Map collection name -> id (name is UNIQUE in the catalog model)."""
        return {c["name"]: c["id"] for c in self.list_collections()}

    def create_collection(self, name: str, description: str) -> str:
        # Collections have NO visibility/title/summary - only name (unique) +
        # description.
        r = self.client.post(
            f"{self.base}/api/catalog/collections/",
            headers=self.h,
            json={"name": name, "description": description},
        )
        r.raise_for_status()
        return r.json()["id"]

    def update_collection(self, collection_id: str, **fields) -> None:
        # PATCH (no trailing slash on the item route, unlike the list route).
        r = self.client.patch(
            f"{self.base}/api/catalog/collections/{collection_id}",
            headers=self.h,
            json=fields,
        )
        r.raise_for_status()

    def add_to_collection(self, collection_id: str, dataset_ids: list) -> int:
        # Trailing slash required; returns count of NEWLY added (idempotent).
        r = self.client.post(
            f"{self.base}/api/catalog/collections/{collection_id}/datasets/",
            headers=self.h,
            json={"dataset_ids": dataset_ids},
        )
        r.raise_for_status()
        return r.json()["added"]

    def mint_embed_token(self, map_id: str, name: str) -> dict:
        # Per-MAP token; community edition allows only default 30-day/no-origin.
        # raw_token is returned ONLY here. Map must have >=1 layer.
        r = self.client.post(
            f"{self.base}/api/maps/{map_id}/embed-tokens",
            headers=self.h,
            json={"name": name},
        )
        r.raise_for_status()
        return r.json()

    def stac_import(self, url: str, items: list, visibility: str = "public") -> list:
        """Register STAC items as raster datasets BY REFERENCE (no download)."""
        r = self.client.post(
            f"{self.base}/api/services/stac/import",
            headers=self.h,
            json={"url": url, "items": items, "visibility": visibility},
        )
        r.raise_for_status()
        return r.json().get("results", r.json())


FETCH_ATTEMPTS = 3


def fetch(url: str) -> bytes:
    """Download url, retrying connect errors and timeouts with backoff.

    An HTTP error status is a real answer from the upstream and is raised at once.
    """
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            r = httpx.get(
                url,
                follow_redirects=True,
                timeout=180.0,
                headers={"User-Agent": "geolens-showcase-seeder/2.0"},
            )
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            if attempt == FETCH_ATTEMPTS:
                raise
            delay = 5 * 2 ** (attempt - 1)
            print(f"  ! {url}: {e!r}; retrying in {delay}s ({attempt}/{FETCH_ATTEMPTS})")
            time.sleep(delay)
        else:
            r.raise_for_status()
            return r.content


def step_expr(column: str, breaks: list, colors: list) -> list:
    """A MapLibre `step` expression (N colors, N-1 breaks) over a numeric column."""
    expr = ["step", ["to-number", ["get", column], 0], colors[0]]
    for b, c in zip(breaks, colors[1:]):
        expr += [b, c]
    return expr


def warn_if_hidden_layers(api: Api, map_id: str, name: str) -> None:
    """Self-check: a public showcase map must not reference non-public data."""
    try:
        v = api.visibility_check(map_id)
    except httpx.HTTPStatusError:
        return
    if v.get("has_non_public"):
        print(
            f"  ! WARNING: {name} references non-public datasets: "
            f"{v.get('non_public_datasets')}"
        )


# --- data feeds ----------------------------------------------------------------


def service_binding_body(api: Api, service_url: str) -> dict:
    """Probe a service URL and shape the request body both binding doors take.

    One function because /services/preview/ (new dataset) and
    /datasets/{id}/reupload/service/preview (convert an existing one) take the
    IDENTICAL body, and the fields all come from the probe rather than from
    anything the caller knows: sending a hand-written url or a guessed
    object_id_field is how pagination silently breaks on a big layer.
    """
    probe = api.probe_service(service_url)
    layers = probe.get("layers") or []
    if not layers:
        raise RuntimeError(f"service exposed no layers: {service_url}")
    selected = probe.get("selected_layer_id")
    layer = next(
        (x for x in layers if x.get("layer_id") == selected and selected is not None),
        layers[0],
    )
    return {
        "url": probe["url"],
        "service_type": probe["service_type"],
        "layer_name": layer["name"],
        "layer_title": layer.get("title"),
        "layer_id": layer.get("layer_id"),
        "object_id_field": layer.get("object_id_field"),
    }


def _print_schema_diff(diff: dict, indent: str = "    ") -> None:
    """Show what a staged service swap would do to the columns and row count.

    Worth printing rather than assuming: this is the moment a service quietly
    renames a column out from under a style, and the diff is the only place it
    is visible before the swap commits.
    """
    old, new = diff.get("row_count_old"), diff.get("row_count_new")
    delta = diff.get("row_count_delta")
    shown = f"{delta:+d}" if isinstance(delta, int) else "?"
    print(f"{indent}rows {old} -> {new} ({shown})")
    for label, key in (("+", "columns_added"), ("-", "columns_removed")):
        names = [c["name"] for c in (diff.get(key) or [])]
        if names:
            print(f"{indent}{label}columns: {', '.join(sorted(names))}")
    for tc in diff.get("type_changes") or []:
        print(
            f"{indent}~type {tc.get('name')}: {tc.get('old_type')} -> {tc.get('new_type')}"
        )


# A single throwaway point: the thing a brand-new service-bound dataset is
# created FROM. It never survives, and nothing ever reads it - the conversion
# that follows replaces the whole table before the dataset reaches a map.
_SERVICE_STUB_FC = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {"placeholder": 1},
            "geometry": {"type": "Point", "coordinates": [0, 0]},
        }
    ],
}

# The summary a stub is COMMITTED with, and it claims nothing on purpose.
# Same class as the gated metadata and the gated map wording, on the one path
# neither of those covers: creation. A summary written here lands BEFORE the
# conversion that would make a live-service claim true, and the origin gates in
# enrich_showcase_metadata only decide whether to OVERWRITE a summary later -
# they cannot un-write one already committed. So a transient conversion failure
# on a fresh seed would leave a public dataset describing a live USGS service
# over a single placeholder point at Null Island. This text is true at the
# moment it is written and stays true if the binding never completes; the real
# description arrives from QUAKE_SUMMARIES once origin proves the binding.
_SERVICE_STUB_SUMMARY = (
    "Earthquake data; binding to the live USGS Recent Earthquakes service."
)
_SERVICE_BOUND_SUMMARY = "A copy of a public service layer; its description follows."


def ingest_service(
    api: Api,
    service_url: str,
    title: str,
    timeout: int = 900,
    stub_summary: str = _SERVICE_STUB_SUMMARY,
) -> str:
    """Create a NEW dataset bound to a live service layer.

    Imported straight from the service through POST /services/preview/, so the
    dataset's first version, the one its Provenance panel lists, is the
    service itself. That door allows one dataset per (owner, service_type, url,
    layer) and refuses a second with 409 `duplicate_source` (the existing_stmt
    guard in sources/router.py). This account can already hold a binding of a
    layer that the lookup by title does not find: the retired heatmap copy
    until repair_quake_layers deletes it, or a dataset retitled by hand. On
    that refusal the dataset is created as a one-point stub and converted
    through the reupload door, which carries no such guard.

    The title is the real one from the first write, since it is the idempotency
    key every later lookup depends on. The SUMMARY is not, and this function
    takes no summary parameter at all: the real description arrives from the
    origin-gated enrichment pass later in the same run, which can choose to
    overwrite a placeholder but cannot un-write a claim made before the binding
    was true.
    """
    print(f"  binding {title} to the live service...")
    body = service_binding_body(api, service_url)
    try:
        job_id = api.service_preview(body)["job_id"]
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 409 or "duplicate_source" not in e.response.text:
            raise
        print("  (this account already binds that layer; going through a stub)")
        dataset_id = api.ingest_geojson(
            "service_stub.geojson",
            json.dumps(_SERVICE_STUB_FC).encode(),
            title,
            stub_summary,
            timeout=timeout,
        )
        convert_to_service(api, dataset_id, service_url, title, timeout=timeout)
        return dataset_id
    api.commit(job_id, title, _SERVICE_BOUND_SUMMARY)
    return api._created(title, api.poll(job_id, timeout=timeout)["dataset_id"])


def convert_to_service(
    api: Api, dataset_id: str, service_url: str, label: str, timeout: int = 900
) -> bool:
    """Re-point an existing dataset at a live service, IN PLACE.

    Idempotent by the dataset's own origin: a dataset already reading from a
    service is left alone, so this is safe to run on every seed. Returns True
    when it actually converted something.

    In place is the whole point. The swap happens server-side against a staging
    table, so the dataset id, the record id, the physical table name and every
    map layer pointing at it all survive - a converted showcase dataset needs no
    map rewiring, and the demo's URLs keep working.
    """
    if api.dataset_origin(dataset_id) == "service":
        print(f"  [ok] {label} already reads from a live service")
        return False
    print(f"  converting {label} to a live service binding...")
    body = service_binding_body(api, service_url)
    staged = api.service_reupload_preview(dataset_id, body)
    _print_schema_diff(staged["schema_diff"])
    api.reupload_commit(dataset_id, staged["job_id"], staged.get("review_fingerprint"))
    api.poll(staged["job_id"], timeout=timeout)
    return True


def refresh_and_report(
    api: Api, dataset_id: str, label: str, timeout: int = 900
) -> bool:
    """Ask the server to re-pull one dataset from its origin, and say how it went.

    Best-effort per dataset: one dataset whose upstream is briefly down must not
    abort a refresh sweep over the others.
    """
    try:
        run = api.refresh_dataset(dataset_id)
        api.poll(run["job_id"], timeout=timeout)
    except (
        httpx.HTTPStatusError,
        httpx.TimeoutException,
        RuntimeError,
        TimeoutError,
    ) as e:
        # Surface the API's structured refusal code (e.g. origin_unavailable
        # vs refresh_not_applicable) - the bare httpx status line hides the
        # difference between "binding incomplete" and "wrong dataset kind",
        # which is the difference between re-importing and giving up.
        detail = ""
        if isinstance(e, httpx.HTTPStatusError):
            try:
                body = e.response.json().get("detail")
                if isinstance(body, dict) and body.get("code"):
                    detail = f" [{body['code']}]"
            except (ValueError, KeyError):
                pass
        print(f"  ! refresh FAILED for {label}: {e}{detail}", file=sys.stderr)
        return False
    # The refresh SUCCEEDED at this point. The count is decoration on the log
    # line, so it gets its own guard: letting a transient failure here escape
    # would report a completed refresh as failed, and worse, this helper is
    # called from refresh_sentinel2_scenes outside main()'s builder isolation,
    # where an exception would abort an otherwise finished seed and skip every
    # remaining scene.
    try:
        n = api.dataset_feature_count(dataset_id)
    except (httpx.HTTPStatusError, httpx.TimeoutException):
        n = "?"
    print(f"  refreshed {label} from its {run['origin_kind']} origin ({n} features)")
    return True


def volcano_feed() -> tuple[bytes, int]:
    """NCEI Significant Volcanic Eruptions (4360 BC-present) as GeoJSON points.

    ~900 eruptions that caused fatalities/damage, VEI>=6, a tsunami or a
    significant quake. Negative years are BCE; year_label is precomputed for
    popups (labels/popups take a single column - compose at ingest).
    """
    feats = []
    page = 1
    while True:
        d = json.loads(fetch(NCEI_VOLCANOES.format(page=page)))
        for it in d.get("items", []):
            lat, lng = it.get("latitude"), it.get("longitude")
            if lat is None or lng is None:
                continue
            year = it.get("year")
            year_label = (
                f"{abs(year)} BC" if isinstance(year, int) and year < 0 else str(year)
            )
            feats.append(
                {
                    "type": "Feature",
                    "properties": {
                        "name": it.get("name"),
                        "country": it.get("country"),
                        "year": year,
                        "year_label": year_label,
                        "vei": it.get("vei"),
                        "deaths": it.get("deathsTotal"),
                        "damage_musd": it.get("damageMillionsDollarsTotal"),
                        "morphology": it.get("morphology"),
                        "elevation_m": it.get("elevation"),
                    },
                    "geometry": {"type": "Point", "coordinates": [lng, lat]},
                }
            )
        if page >= int(d.get("totalPages", 1)):
            break
        page += 1
    fc = {"type": "FeatureCollection", "features": feats}
    return json.dumps(fc).encode(), len(feats)


_SSHS = [
    (137, "Cat 5"),
    (113, "Cat 4"),
    (96, "Cat 3"),
    (83, "Cat 2"),
    (64, "Cat 1"),
    (34, "TS"),
]


def _sshs(wind_kt: int) -> str:
    for floor, label in _SSHS:
        if wind_kt >= floor:
            return label
    return "TD"


def _hurdat2_storms() -> list[tuple[str, int, list[dict]]]:
    """Parse the HURDAT2 best-track text into (name, season, fixes) tuples.

    Shared by every HURDAT2 feed below so the record layout is read in exactly
    one place: the format is positional and undocumented in the file itself, so
    a second copy of this parser is a second thing to keep correct.
    """
    txt = fetch(HURDAT2_ATLANTIC).decode("ascii", "replace")
    storms: list[tuple[str, int, list[dict]]] = []
    name, year, fixes = "", 0, []
    for line in txt.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if not parts or not parts[0]:
            continue
        if parts[0][:2] in ("AL", "EP", "CP") and len(parts[0]) == 8:
            if fixes:
                storms.append((name, year, fixes))
            name = parts[1].title() if parts[1] != "UNNAMED" else "Unnamed"
            year = int(parts[0][4:8])
            fixes = []
            continue
        if len(parts) < 9:
            continue
        try:
            lat = float(parts[4][:-1]) * (1 if parts[4][-1] == "N" else -1)
            lng = float(parts[5][:-1]) * (1 if parts[5][-1] in ("E",) else -1)
            wind = int(parts[6])
        except (ValueError, IndexError):
            continue
        pres = int(parts[7]) if parts[7].lstrip("-").isdigit() else -999
        fixes.append(
            {
                "date": parts[0],
                "landfall": parts[2] == "L",
                "status": parts[3],
                "lat": lat,
                "lng": lng,
                "wind": wind,
                "pres": None if pres <= 0 else pres,
            }
        )
    if fixes:
        storms.append((name, year, fixes))
    return storms


def _hurdat2_leg_is_sane(a: dict, b: dict) -> bool:
    """Reject bogus position jumps between two consecutive fixes.

    There are none in the Atlantic basin, but a malformed row would otherwise
    draw a line across the map - and, on the exposure map, buffer a 100 km
    corridor along it.
    """
    return abs(a["lng"] - b["lng"]) <= 90 and abs(a["lat"] - b["lat"]) <= 30


def hurdat2_feed(min_year: int = 1950, min_peak_kt: int = 96) -> tuple[bytes, int, int]:
    """NOAA HURDAT2 Atlantic best tracks -> per-6h-SEGMENT LineString GeoJSON.

    Keeps storms from `min_year` whose peak intensity reached `min_peak_kt`
    (96 kt = Cat 3, "major hurricane"). Each segment carries the storm name,
    season, status, wind, pressure and Saffir-Simpson category AT that leg, so
    a single track changes color/width as the storm intensifies and decays.
    Returns (geojson_bytes, n_storms, n_segments).
    """
    feats, n_storms = [], 0
    for name, year, fixes in _hurdat2_storms():
        if year < min_year or not fixes:
            continue
        if max(f["wind"] for f in fixes) < min_peak_kt:
            continue
        n_storms += 1
        for a, b in zip(fixes, fixes[1:]):
            if not _hurdat2_leg_is_sane(a, b):
                continue
            feats.append(
                {
                    "type": "Feature",
                    "properties": {
                        "name": name,
                        "season": year,
                        "month": int(a["date"][4:6]),
                        "status": a["status"],
                        "wind_kt": a["wind"],
                        "pressure_mb": a["pres"],
                        "category": _sshs(a["wind"]),
                        "landfall": 1 if (a["landfall"] or b["landfall"]) else 0,
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[a["lng"], a["lat"]], [b["lng"], b["lat"]]],
                    },
                }
            )
    fc = {"type": "FeatureCollection", "features": feats}
    return json.dumps(fc).encode(), n_storms, len(feats)


def hurdat2_major_leg_feed(
    min_year: int = 1950, min_kt: int = 96
) -> tuple[bytes, int, int]:
    """HURDAT2 -> ONE MultiLineString per storm, holding only its Cat 3+ legs.

    The buffer input for the Hurricane Exposure map, and shaped by two hard
    constraints rather than by taste:

    * The analysis API has no attribute filter, so "the Category 3+ segments"
      has to exist as its own dataset before it can be buffered.
    * A buffer is 1:1, and the buffered corridors are then the OVERLAY layer of
      an intersect, which is capped at 1,000 features. One feature per STORM
      (~260 since 1950) stays comfortably inside that; one per 6-hour leg
      (~1,900) would too, but it would also make the intersect emit one row per
      leg, and then a region's row count would be "legs that reached me", not
      "storms that reached me" - which is the number the map grades on.

    A leg is Cat 3+ when the fix it starts at is, the same rule the Hurricane
    Alley map colors by, so these are exactly that map's orange-through-magenta
    legs. Returns (geojson_bytes, n_storms, n_legs).
    """
    feats, n_legs = [], 0
    for name, year, fixes in _hurdat2_storms():
        if year < min_year or not fixes:
            continue
        legs = [
            [[a["lng"], a["lat"]], [b["lng"], b["lat"]]]
            for a, b in zip(fixes, fixes[1:])
            if a["wind"] >= min_kt and _hurdat2_leg_is_sane(a, b)
        ]
        if not legs:
            continue
        n_legs += len(legs)
        peak = max(f["wind"] for f in fixes)
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "name": name,
                    "season": year,
                    "peak_wind_kt": peak,
                    "peak_category": _sshs(peak),
                    "major_legs": len(legs),
                    "landfall": 1 if any(f["landfall"] for f in fixes) else 0,
                },
                "geometry": {"type": "MultiLineString", "coordinates": legs},
            }
        )
    fc = {"type": "FeatureCollection", "features": feats}
    return json.dumps(fc).encode(), len(feats), n_legs


def _geom_bbox(geom: dict) -> tuple[float, float, float, float] | None:
    """(minx, miny, maxx, maxy) of a GeoJSON geometry, or None if it has no
    coordinates. Natural Earth carries no per-feature bbox, so it is walked."""
    xs: list[float] = []
    ys: list[float] = []

    def walk(coords) -> None:
        if coords and isinstance(coords[0], (int, float)):
            xs.append(coords[0])
            ys.append(coords[1])
            return
        for part in coords or ():
            walk(part)

    walk((geom or {}).get("coordinates") or [])
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def coastal_regions_feed() -> tuple[bytes, int]:
    """Natural Earth admin-1 -> the Atlantic-basin regions, as intersect input.

    Two output columns only, and the names matter: intersect REFUSES two layers
    that share any column name, and the overlay side carries the HURDAT2 track
    columns (name, season, peak_wind_kt, peak_category, major_legs, landfall).
    So the admin-1 name lands as `region`, never as `name`.

    `region` is also the dissolve key, which groups on a single column, so it
    has to identify a region on its own: names repeat across countries (there
    is more than one Cordoba), and two regions sharing a name would dissolve
    into one polygon holding both. Repeats are qualified with their country;
    unique names are left clean so the popup reads "Florida", not
    "Florida (United States of America)".
    """
    fc = json.loads(fetch(NE_ADMIN1_10M))
    west, south, east, north = ATLANTIC_BASIN_BBOX
    kept = []
    for feat in fc["features"]:
        box = _geom_bbox(feat.get("geometry") or {})
        if box is None:
            continue
        minx, miny, maxx, maxy = box
        if maxx < west or minx > east or maxy < south or miny > north:
            continue
        p = feat["properties"]
        name = p.get("name") or p.get("name_en") or p.get("gn_name")
        country = p.get("admin")
        if not name or not country:
            continue
        kept.append((feat, str(name), str(country)))

    seen: dict[str, int] = {}
    for _, name, _country in kept:
        seen[name] = seen.get(name, 0) + 1
    feats = []
    for feat, name, country in kept:
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "region": name if seen[name] == 1 else f"{name} ({country})",
                    "country": country,
                },
                "geometry": feat["geometry"],
            }
        )
    return json.dumps({"type": "FeatureCollection", "features": feats}).encode(), len(
        feats
    )


def meteorite_feed() -> tuple[bytes, int]:
    """NASA/Meteoritical Society meteorite landings CSV -> GeoJSON points.

    Drops rows without coordinates, the known (0,0) bogus-location rows, and
    out-of-range positions (the CSV includes Meridiani Planum - found on MARS
    by the Opportunity rover - at reclong 354.5); parses year out of the
    US-style timestamp; precomputes mass_kg (mass is grams upstream).

    The FULL ~32k located set ships deliberately: above 5,000 features the
    viewer switches to server-side cluster tiles, and that
    path projects the cols=-requested attribute columns onto unclustered
    features - so Fell/Found colors, mass-graded radii and popups work past
    cluster max zoom. Requires a backend at or after that fix.
    """
    rows = csv.DictReader(io.StringIO(fetch(METEORITES_CSV).decode("utf-8-sig")))
    feats = []
    for r in rows:
        try:
            lat, lng = float(r["reclat"]), float(r["reclong"])
        except (TypeError, ValueError, KeyError):
            continue
        if (lat, lng) == (0.0, 0.0):
            continue
        if abs(lat) > 90 or abs(lng) > 180:
            continue  # Mars rocks and other off-planet coordinates
        m = re.search(r"\b(\d{4})\b", r.get("year") or "")
        year = int(m.group(1)) if m else None
        if year is not None and not (600 <= year <= 2026):
            year = None
        try:
            mass_g = float(r.get("mass (g)") or "")
        except ValueError:
            mass_g = None
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "name": r.get("name"),
                    "recclass": r.get("recclass"),
                    "mass_kg": round(mass_g / 1000.0, 3) if mass_g else None,
                    "year": year,
                    "fall": r.get("fall"),
                },
                "geometry": {"type": "Point", "coordinates": [lng, lat]},
            }
        )
    fc = {"type": "FeatureCollection", "features": feats}
    return json.dumps(fc).encode(), len(feats)


OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def fetch_osm_overlays(bbox: tuple) -> tuple:
    """Fetch OSM hiking/climbing routes + named peaks within `bbox` (W, S, E, N),
    CLIPPED to the bbox, as two GeoJSON FeatureCollections (routes, peaks).

    Why the clip matters: any vector draped on MapLibre terrain must stay inside
    the DEM footprint. Outside the footprint there are no DEM tiles, and MapLibre
    renders those areas at the mapbox-encoding floor (-10000 m), so a line leaving
    the footprint would plunge into that void. We keep only the in-bbox vertices.

    Best-effort: returns empty FeatureCollections (so the terrain map still builds)
    if Overpass is unreachable.
    """
    w, s, e, n = bbox
    empty = {"type": "FeatureCollection", "features": []}
    q = (
        "[out:json][timeout:60];"
        f'(way["highway"~"path|footway|track|steps"]({s},{w},{n},{e}););out geom;'
        f'node["natural"="peak"]({s},{w},{n},{e});out;'
    )
    try:
        # Overpass rejects requests without a User-Agent (HTTP 406).
        r = httpx.post(
            OVERPASS_URL,
            data={"data": q},
            timeout=120.0,
            headers={"User-Agent": "geolens-showcase-seeder/2.0"},
        )
        r.raise_for_status()
        elements = r.json().get("elements", [])
    except Exception as ex:  # noqa: BLE001 - overlays are best-effort decoration
        print(f"  ! OSM overlay fetch failed ({ex}); building terrain without trails")
        return dict(empty), dict(empty)

    def inside(lat, lng):
        return s <= lat <= n and w <= lng <= e

    def emit(run, tags, out):
        if len(run) >= 2:
            out.append(
                {
                    "type": "Feature",
                    "properties": {
                        "name": tags.get("name") or tags.get("ref") or "Alpine route",
                        "sac_scale": tags.get("sac_scale", ""),
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[p["lon"], p["lat"]] for p in run],
                    },
                }
            )

    routes = []
    for el in elements:
        if el.get("type") != "way":
            continue
        tags = el.get("tags", {})
        run = []
        for p in el.get("geometry") or []:
            if inside(p["lat"], p["lon"]):
                run.append(p)
            else:
                emit(run, tags, routes)
                run = []
        emit(run, tags, routes)

    peaks = []
    for el in elements:
        if el.get("type") != "node" or "lat" not in el:
            continue
        if not inside(el["lat"], el["lon"]):
            continue
        t = el.get("tags", {})
        nm = t.get("name")
        ele = t.get("ele", "")
        if not nm or nm == "peak":  # skip unnamed summits
            continue
        peaks.append(
            {
                "type": "Feature",
                "properties": {
                    "label": f"{nm} ({ele} m)" if ele else nm,
                    "name": nm,
                    "ele": ele,
                },
                "geometry": {"type": "Point", "coordinates": [el["lon"], el["lat"]]},
            }
        )

    return (
        {"type": "FeatureCollection", "features": routes},
        {"type": "FeatureCollection", "features": peaks},
    )


def fetch_swissalti_tiles() -> dict:
    """Return {tag: href} for every swissALTI3D 2m (EPSG:2056, 2024) COG tile
    intersecting SWISSALTI_BBOX, following STAC pagination.

    The swisstopo STAC API caps a page at ~100 features, so a regional AOI spans
    several pages - follow rel="next" until exhausted. Each 1 km tile exposes
    both a 0.5 m and a 2 m asset; we keep the 2 m (`_2_2056_`) COG, keyed by its
    EEEE-NNNN tag (e.g. 2617-1091) so re-runs dedupe to one dataset per tile.
    """
    tiles: dict[str, str] = {}
    url = SWISSALTI_STAC
    while url:
        page = json.loads(fetch(url))
        for f in page.get("features", []):
            for a in f.get("assets", {}).values():
                href = a.get("href", "")
                if (
                    href.endswith(".tif")
                    and "_2_2056_" in href
                    and "swissalti3d_2024_" in href
                ):
                    tag = os.path.basename(href).split("_")[2]  # e.g. 2617-1091
                    tiles[tag] = href
        url = next(
            (
                link["href"]
                for link in page.get("links", [])
                if link.get("rel") == "next"
            ),
            None,
        )
    return tiles


# --- idempotency helpers -------------------------------------------------------


def _map_exists(api: Api, name: str) -> bool:
    return name in api.list_maps()


def _keep_existing_map(
    name: str, exists: bool, force: bool, force_pinned: bool
) -> bool:
    """Whether a builder must leave the map row that is already there alone.

    Pure - no API call, no printing - so the whole truth table is
    testable, and ONE function rather than a condition spelled out in each
    builder, so a builder added later cannot quietly grow its own rule and drop
    a pinned map's uuid on the floor:

        not exists                      -> False  build it
        exists, no force                -> True   the long-standing skip
        exists, force, not pinned       -> False  --force means recreate
        exists, force, pinned           -> True   its id/share token are
                                                  addressed from outside this
                                                  repo (PINNED_MAP_NAMES)
        exists, force, pinned, override -> False  --force-pinned

    False on that last line means only that this function stops holding the
    builder back, and what the builder does with that freedom is not uniform.
    For every builder but build_sentinel2 it is create_map() beside the
    existing row, so after --force --force-pinned the old map is still there,
    still holding the uuid and the share token geolens-examples links, while
    the name resolves to the fresh row; moving those references onto the new
    ids, or deleting the old row, is the operator's job. build_sentinel2 is the
    exception in BOTH directions: this same False sends it through the
    stale-map loop, which deletes every row under the name - and their share
    links - before rebuilding, so there --force-pinned really does destroy the
    externally referenced uuid.

    True is likewise not the whole story for one caller. Six of the seven
    builders that own a pinned-eligible map treat True as "return, do nothing",
    which is right for them: their layers point at datasets this seeder can
    refresh in place, so there is no repair a rebuild would perform that a
    plain re-run does not. build_sentinel2 is different - its layers point at
    scenes imported BY REFERENCE, and `--only sentinel2 --force` is the
    documented repair for an instance seeded before item_href was sent. So it
    reads this True as "keep the ROW", not "do nothing": it runs the whole
    force path and rebinds the existing map's layers in place
    (_replace_map_layers), which is the only shape that repairs the scenes
    without minting the new uuid --force-pinned would.
    """
    if not exists:
        return False
    if not force:
        return True
    return name in PINNED_MAP_NAMES and not force_pinned


def _announce_kept_map(name: str, force: bool, note: str = "") -> str:
    """The one line a builder prints when _keep_existing_map said keep.

    Returns the marker the builder returns, so the sentence printed here and
    the outcome main() reports cannot drift apart: a pinned keep is "(pinned)"
    and an ordinary skip is "(skipped)". They read the same to a builder and
    differently to the operator, which is the point - "use --force to recreate"
    is the opposite of what --force does to a pinned map.

    Separate from the decision so that stays pure. The force case has to name
    the flag that lifts the pin: an operator who typed --force and watched
    nothing happen will otherwise go delete the map by hand, which is the exact
    outcome the pin exists to prevent. It also has to say what the flag really
    does, because "recreate" would be a promise this seeder does not keep - the
    builder builds a fresh row and leaves this one standing. That is true of
    every builder that reaches this line: build_sentinel2, whose --force-pinned
    path does delete the row, never prints it under force (it repairs instead
    of returning), so the sentence cannot be read against the wrong map.
    """
    if force:
        print(
            f"  [pinned] {name} kept as-is: geolens-examples addresses this map "
            "by id (see PINNED_MAP_NAMES). --force-pinned lifts the pin, which "
            "builds a FRESH map beside this one; this row keeps its id and "
            "share links until you move those references or delete it"
        )
        return "(pinned)"
    print(f"  [skip] {name} already exists{note}")
    return "(skipped)"


def rename_legacy_maps(api: Api) -> None:
    """Migrate maps that were created under an older name, keeping their ids.

    Builders and the passes after them find maps by NAME, so a rename without
    this leaves the old map sitting there under its old name while the builder
    creates a second one beside it. Renaming only when the old name exists AND
    the new one does not keeps that from happening in either direction.
    """
    maps = api.list_maps()
    for name, legacy in LEGACY_MAP_NAMES:
        if legacy in maps and name not in maps:
            api.set_view(maps[legacy], name=name)
            maps[name] = maps.pop(legacy)
            print(f"  renamed map {legacy!r} -> {name!r}")


def _replace_map_layers(api: Api, map_id: str, layers: list[dict]) -> int:
    """Swap a map's whole layer stack, leaving the map ROW alone.

    This is what lets build_sentinel2 repair a pinned map
    under plain --force: a layer points at a dataset id, the scene re-import
    mints new ids, and the map's uuid and share tokens have to survive because
    geolens-examples addresses them. Delete-then-add is the only shape that
    rebinds the stack without a new map row.

    The force path has already cleared the old scenes' layers, by the
    MapLayer.dataset_id ON DELETE CASCADE or by removing them from a kept row,
    so the delete pass here is not usually the one doing the work - it is what
    catches the layers whose scene was deliberately kept because another map
    shares it. Skipping the pass would leave those beside the fresh stack as
    duplicates.

    Returns the number of layers added.
    """
    for layer in api.get_map(map_id).get("layers", []):
        api.delete_layer(map_id, layer["id"])
    for body in layers:
        api.add_layer(map_id, body)
    return len(layers)


def _rows_to_rebind(newest: str | None, retained: list[str]) -> list[str]:
    """Every map row a pinned repair has to rebind, primary first, deduped.

    `retained` is every same-named row the force path
    kept instead of deleting; `newest` is the one list_maps() resolves, which
    is what the seeder's other passes target and therefore the primary. They
    overlap in the ordinary case and must not be rebound twice.

    Older duplicates can exist because --force stacks a second map beside
    the first rather than replacing it. They are not cosmetic here: the scene
    deletion cascades EVERY retained row's layers away at once, so a row left
    unrebound keeps its uuid and becomes an EMPTY map. Guessing which
    duplicate the examples link is not possible from inside this repo, and it
    does not have to be - the loop that kept them already knows all their ids,
    so all of them get the fresh stack.
    """
    rows: list[str] = []
    for row_id in ([newest] if newest else []) + retained:
        if row_id not in rows:
            rows.append(row_id)
    return rows


def _rebind_pinned_rows(
    api: Api, rows: list[str], name: str, layers: list[dict], view: dict
) -> str:
    """Give every row in `rows` the same fresh layer stack and view.

    Returns the primary (rows[0]) - the id the builder
    reports and the rest of the seeder resolves. Rebinding is deliberately not
    conditional on a row being a duplicate: an empty map and a stale map fail
    the same way for whoever follows the link, and the work is one small
    request per row.
    """
    for index, row_id in enumerate(rows):
        _replace_map_layers(api, row_id, layers)
        api.set_view(row_id, **view)
        warn_if_hidden_layers(api, row_id, name)
        if index:
            print(f"  [pinned] also rebound duplicate row {row_id}")
    return rows[0]


def _find_under_either_title(
    by_title: dict, title: str, legacy: str | None
) -> tuple[str | None, bool]:
    """Locate a dataset under its current title or the one it used to have.

    Finding and RENAMING are deliberately separate steps. A live instance was
    seeded under the old title and a plain lookup on the new one would miss it
    and ingest a duplicate alongside - but the rename must not happen until
    whatever the new title CLAIMS is actually true. See _adopt_title.

    Returns (dataset_id, found_under_legacy_title).
    """
    if title in by_title:
        return by_title[title], False
    if legacy and legacy in by_title:
        return by_title[legacy], True
    return None, False


def _adopt_title(api: Api, by_title: dict, dataset_id: str, title: str, legacy: str):
    """Move a dataset onto its new title, once the new title is true of it.

    Called only AFTER the work the title describes has succeeded. The title is
    not cosmetic here: it is the key SHOWCASE_METADATA is looked up by, so
    renaming first would have the enrichment pass write "read LIVE from the
    USGS service, M2.5+" over a dataset still holding the old M4.5 upload if
    the conversion between the two failed. The builders are isolated so one
    failure cannot kill a seed, which means the passes downstream run either
    way - so the rename has to be the last step, not the first.
    """
    api.patch_dataset(dataset_id, title=title)
    by_title[title] = dataset_id
    by_title.pop(legacy, None)
    print(f"  retitled {legacy!r} -> {title!r}")


def ensure_quake_datasets(api: Api, by_title: dict) -> str:
    """The earthquake dataset, bound to the live USGS service; returns its id.

    Idempotent on every axis that can differ between instances:

    * A fresh instance has none, and it is created straight from the service
      (no download, no upload).
    * An older instance has it under the OLD M4.5+ title holding UPLOADED
      GeoJSON. The data binding converts in place, then the title migrates -
      the dataset id and map layers survive both, so the Restless Earth map
      keeps working through the upgrade without being touched.
    * An already-converted instance hits neither path and pays one GET.

    --force does NOT reach here, deliberately. Everywhere else force means
    "re-ingest instead of reusing", but there is nothing to re-download from a
    service binding, and creating a second one would orphan the dataset the
    Restless Earth map's layers point at. A stale binding is fixed by
    converting, which this already does on every run. The map row
    is pinned for the same shape of reason - the examples embed it by share
    token, and a token belongs to a map id.
    """
    ds, under_legacy = _find_under_either_title(
        by_title, QUAKES_TITLE, QUAKES_TITLE_LEGACY
    )
    if ds is None:
        ds = ingest_service(api, USGS_QUAKES_SERVICE, QUAKES_TITLE)
        by_title[QUAKES_TITLE] = ds
        return ds
    # Convert BEFORE renaming. If this raises, the dataset keeps its old title,
    # so the enrichment and styling passes downstream - which run regardless,
    # because builders are isolated - find no entry for it and leave its M4.5
    # summary alone rather than advertising a live M2.5 service over
    # unconverted uploaded data.
    convert_to_service(api, ds, USGS_QUAKES_SERVICE, QUAKES_TITLE)
    if under_legacy:
        _adopt_title(api, by_title, ds, QUAKES_TITLE, QUAKES_TITLE_LEGACY)
    return ds


def _get_or_ingest(
    api: Api,
    by_title: dict,
    title: str,
    filename: str,
    data_fn,
    summary: str,
    force: bool = False,
    timeout: int = 300,
) -> str:
    """Reuse a dataset by title, or ingest it from data_fn() (bytes)."""
    if not force and title in by_title:
        print(f"  [reuse] {title}")
        return by_title[title]
    data = data_fn()
    print(f"  ingesting {title} ({len(data) // 1024} KB)...")
    ds = api.ingest_geojson(filename, data, title, summary, timeout=timeout)
    by_title[title] = ds
    return ds


def _get_or_analyze(
    api: Api,
    by_title: dict,
    title: str,
    source_id: str,
    operation: str,
    summary: str,
    force: bool = False,
    timeout: int = 1800,
    **params,
) -> str:
    """Reuse a derived dataset by title, or compute it through the analysis API.

    The `_get_or_ingest` contract for the operations that BUILD data instead of
    uploading it, with one extra step: materialize registers its output PRIVATE
    and titled but summary-less, so the result is published and described here.
    Publishing every link is not cosmetic - provenance is redacted per viewer,
    and one private dataset anywhere in the chain blanks the panel for the
    anonymous visitor the showcase exists for.
    """
    if not force and title in by_title:
        print(f"  [reuse] {title}")
        ds = by_title[title]
    else:
        print(f"  {operation} -> {title}...")
        ds = api.analysis_materialize(
            source_id, operation, title, timeout=timeout, **params
        )
    # On BOTH paths, not just after a fresh materialize: a run that died between
    # the job completing and this line would otherwise leave a private,
    # summary-less dataset that every later run happily reuses.
    current = api.get_dataset(ds)
    if current.get("visibility") != "public" or current.get("summary") != summary:
        api.patch_dataset(ds, visibility="public", summary=summary)
    by_title[title] = ds
    return ds


# --- prune ----------------------------------------------------------------------


def prune(api: Api) -> None:
    """Delete the retired first-generation showcase content by exact name."""
    print("\n[prune] removing retired first-generation showcase content")
    maps = api.list_maps()
    for name in RETIRED_MAPS:
        if name not in maps:
            continue
        # The retired and pinned lists are meant to be disjoint -
        # both pin tuples say so in words - but this is a delete keyed on a
        # name, so it checks instead of trusting the comment. Same below for
        # the titles.
        if name in PINNED_MAP_NAMES:
            print(f"  = kept, externally pinned (map): {name}")
            continue
        api.delete_map(maps[name])
        print(f"  - map: {name}")
    for d in api.list_own_datasets():
        if d["title"] in RETIRED_DATASETS:
            if d["title"] in PINNED_DATASET_TITLES:
                print(f"  = kept, externally pinned (dataset): {d['title']}")
                continue
            try:
                api.delete_dataset(d["id"], d["title"])
                print(f"  - dataset: {d['title']}")
            except httpx.HTTPStatusError as e:
                print(f"  ! could not delete dataset {d['title']}: {e}")
    colls = api.collections_by_name()
    for name in RETIRED_COLLECTIONS:
        if name in colls:
            try:
                api.delete_collection(colls[name])
                print(f"  - collection: {name}")
            except httpx.HTTPStatusError as e:
                print(f"  ! could not delete collection {name}: {e}")


# --- maintenance entry points ------------------------------------------------
# Each returns a process exit code and is terminal: main() runs one and exits.


def _legacy_heat_copies(api: Api) -> list[str]:
    """Ids of every owned dataset titled QUAKES_HEAT_LEGACY_TITLE.

    Titles are not unique, and datasets_by_title keeps only the newest match.
    """
    return [
        d["id"]
        for d in api.list_own_datasets()
        if d.get("title") == QUAKES_HEAT_LEGACY_TITLE
    ]


def _normalized_service_uri(uri: str | None) -> str:
    """*uri* with its scheme and host lowercased and repeated or trailing
    slashes dropped from its path, so a re-entered binding still compares."""
    if not uri:
        return ""
    parts = urlsplit(uri.strip())
    path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def _is_usgs_detail(detail: dict) -> bool:
    """Whether a dataset detail reads from the USGS quake layer itself."""
    return detail.get("origin") == "service" and _normalized_service_uri(
        detail.get("origin_uri")
    ) == _normalized_service_uri(USGS_QUAKES_SERVICE)


def _is_usgs_binding(api: Api, dataset_id: str) -> bool:
    """Whether the dataset reads from the USGS quake layer itself."""
    return _is_usgs_detail(api.dataset_detail(dataset_id))


def refresh_quakes(api: Api) -> int:
    """Re-pull the earthquake bindings from the USGS service they read.

    Thin by design - the server owns everything about WHERE the data comes from,
    so this is a POST and a poll per binding. Nothing is downloaded here and no
    geometry crosses the wire from this machine.

    This is the demo's cron job: Community registers no refresh scheduler, so
    "last 30 days" only stays true because something outside the app calls this.
    A retired heatmap copy that repair_quake_layers had to keep is refreshed
    too (see _refresh_legacy_heat_copy). Exits zero only when every binding a
    map draws from refreshed.
    """
    print("Refreshing the earthquake data from its USGS service binding...")
    by_title = api.datasets_by_title()
    try:
        ok = _refresh_quake_dataset(api, by_title)
    except httpx.HTTPError as e:
        print(f"  ! could not check {QUAKES_TITLE!r}: {e}", file=sys.stderr)
        ok = False
    for legacy in _legacy_heat_copies(api):
        try:
            copy_ok = _refresh_legacy_heat_copy(api, legacy)
        except httpx.HTTPError as e:
            print(
                f"  ! could not check {QUAKES_HEAT_LEGACY_TITLE!r} ({legacy}): {e}",
                file=sys.stderr,
            )
            copy_ok = False
        ok = ok and copy_ok
    return 0 if ok else 1


def _refresh_quake_dataset(api: Api, by_title: dict) -> bool:
    """Refresh the earthquake dataset; False when it is missing, not bound to
    the USGS quake layer, or the refresh failed."""
    ds, under_legacy = _find_under_either_title(
        by_title, QUAKES_TITLE, QUAKES_TITLE_LEGACY
    )
    if ds is None:
        # A failure, not a skip. This is the demo's cron entry point, so a zero
        # exit means "the quakes are current" to whatever is watching it, and a
        # missing dataset is a half-seeded instance that needs a person.
        print(
            f"  ! no dataset titled {QUAKES_TITLE!r} - the showcase is not fully "
            "seeded; run a normal seed",
            file=sys.stderr,
        )
        return False
    detail = api.dataset_detail(ds)
    origin = detail.get("origin")
    if origin != "service":
        # Refusing beats "refreshing" an upload-origin dataset into a 409: this
        # instance predates the service conversion and needs a seed run (which
        # converts in place) before a refresh means anything. No rename either -
        # the new title would claim a live service this dataset is not yet
        # reading from.
        print(
            f"  ! {QUAKES_TITLE!r} still has origin {origin!r}, not 'service' - "
            "run a normal seed first to convert it",
            file=sys.stderr,
        )
        return False
    if not _is_usgs_detail(detail):
        print(
            f"  ! {QUAKES_TITLE!r} is bound to {detail.get('origin_uri')!r}, "
            "not the USGS quake layer",
            file=sys.stderr,
        )
        return False
    # Origin proves the conversion already landed, so the new title is true of
    # this dataset now. A seed whose rename step failed after converting is
    # finished here rather than left half-migrated.
    if under_legacy:
        _adopt_title(api, by_title, ds, QUAKES_TITLE, QUAKES_TITLE_LEGACY)
    return refresh_and_report(api, ds, QUAKES_TITLE)


def _refresh_legacy_heat_copy(api: Api, legacy: str) -> bool:
    """Keep a retained heatmap copy current while a map may still draw it.

    A copy bound to the USGS quake layer is always refreshed: a non-admin
    cannot see every map that draws it, so "no consumers" cannot be proven.
    A copy bound to another service fails. An unbound copy cannot be refreshed
    and fails unless an admin sees no map drawing it. Returns False on a
    failure.
    """
    label = f"{QUAKES_HEAT_LEGACY_TITLE!r} ({legacy})"
    detail = api.dataset_detail(legacy)
    if _is_usgs_detail(detail):
        return refresh_and_report(api, legacy, QUAKES_HEAT_LEGACY_TITLE)
    if detail.get("origin") == "service":
        problem = f"is bound to {detail.get('origin_uri')!r}, not the USGS quake layer"
    elif api.dataset_maps(legacy):
        problem = "is still drawn on a map but is not bound to the service"
    elif "admin" not in api.roles:
        problem = (
            "is not bound to the service, and a non-admin account cannot see "
            "every map that may draw it"
        )
    else:
        print(f"  [skip] {label}: no map draws it")
        return True
    print(f"  ! {label} {problem}; run a normal seed as an admin", file=sys.stderr)
    return False


def refresh_sentinel2_scenes(api: Api) -> None:
    """Refresh every imported Sentinel-2 scene from its STAC origin.

    Run at the end of a normal seed rather than as its own flag. The scenes are
    stac-origin and therefore refreshable, and firing one refresh each gives the
    Source panel a real run history to show - which is the point: a scene that
    has never been refreshed displays an empty panel, and the by-reference story
    this map exists to tell is exactly that the data is not a local copy.

    Best-effort and never fatal: this runs after everything is already built.
    """
    scenes = [
        d for d in api.list_own_datasets() if d["title"].startswith("Sentinel-2 TCI ")
    ]
    if not scenes:
        return
    print(f"\nRefreshing {len(scenes)} Sentinel-2 scenes from their STAC origin...")
    for d in scenes:
        refresh_and_report(api, d["id"], d["title"])


def refresh_hurdat2(api: Api) -> int:
    """Pull a new HURDAT2 release into the tracks, then rebuild what derives.

    Two different refresh mechanics, because the datasets are two different
    kinds of thing:

    * The two TRACK datasets are uploads, so they swap in place and keep their
      ids - the Hurricane Alley map and the exposure map's legs layer are
      untouched by this.
    * The three DERIVED datasets cannot be refreshed at all. Materialize always
      registers a NEW dataset, so there is no in-place door: a replacement
      chain is computed BESIDE the old one, the map layer is swapped onto it,
      and only then is the superseded chain deleted. The exposure MAP survives
      with its id intact, and a failure anywhere in the rebuild leaves the map
      untouched rather than half-torn-down.
    """
    print("Re-fetching HURDAT2 and rebuilding the derived exposure chain...")
    by_title = api.datasets_by_title()
    tracks_ds = by_title.get(HURDAT2_TRACKS_TITLE)
    legs_ds = by_title.get(HURDAT2_LEGS_TITLE)
    if tracks_ds is None or legs_ds is None:
        print(
            "  ! the HURDAT2 track datasets are not seeded yet - run a normal "
            "seed before refreshing them",
            file=sys.stderr,
        )
        return 1

    data, n_storms, n_segs = hurdat2_feed()
    print(f"  {n_storms} major storms, {n_segs} track segments")
    api.reupload_geojson(tracks_ds, "atlantic_hurricanes.geojson", data)
    print(f"  refreshed in place: {HURDAT2_TRACKS_TITLE}")
    data, n_storms, n_legs = hurdat2_major_leg_feed()
    print(f"  {n_storms} major storms, {n_legs} Category 3+ legs")
    api.reupload_geojson(legs_ds, "hurricane_major_legs.geojson", data)
    print(f"  refreshed in place: {HURDAT2_LEGS_TITLE}")

    map_id = api.list_maps().get(EXPOSURE_MAP)
    if map_id is None:
        print(f"  [skip] no {EXPOSURE_MAP!r} map - refreshed the tracks only")
        return 0

    # BUILD FIRST, then swap, then delete. Deleting up front would leave the
    # public exposure map without its headline layer for as long as the rebuild
    # takes, and permanently if the rebuild failed - a worker outage or an
    # analysis error would strand the demo mid-operation. Building beside the
    # old chain means any failure below leaves the MAP exactly as it was.
    # The cost is that the three derived datasets exist twice for the length of
    # the rebuild, which matters only on an instance with a tight dataset quota.
    #
    # The layer being replaced is found by NAME, not by dataset id. A run that
    # died between materializing and swapping leaves newer same-titled datasets
    # behind, so a title lookup would return an id the map has never pointed at,
    # match no layer, and the retry would stack a second choropleth on top of
    # the first instead of replacing it.
    old_layer_ids = [
        layer["id"]
        for layer in api.get_map(map_id).get("layers", [])
        if layer.get("display_name") == EXPOSURE_LAYER_NAME
    ]

    try:
        chain = _build_exposure_chain(api, by_title, force_analysis=True)
    except (httpx.HTTPStatusError, httpx.TimeoutException, RuntimeError, TimeoutError):
        # The tracks are already swapped and the chain is not, so the map's legs
        # layer is a season ahead of its choropleth until this succeeds. That is
        # inherent: reupload has no staging handle to roll back, and the chain
        # can only be computed FROM the updated legs. Say so plainly rather than
        # let a stack trace imply the map is untouched - re-running is the fix,
        # and re-running is safe.
        print(
            "\n  ! the track data was replaced but the exposure chain was NOT "
            "rebuilt.\n  ! The exposure map now shows new storm legs against a "
            "choropleth computed\n  ! from the previous release. Re-run "
            "--refresh-hurdat2 to finish; it is idempotent.",
            file=sys.stderr,
        )
        raise

    # Swap: the new layer goes on before the old one comes off, so the map is
    # never without an exposure layer.
    api.add_layer(map_id, _exposure_layer_body(chain["exposure"]))
    for layer_id in old_layer_ids:
        api.delete_layer(map_id, layer_id)
    print(f"  swapped in the rebuilt exposure layer on map {map_id}")

    # Now delete every chain-titled dataset EXCEPT the three just built. That
    # covers the superseded chain and also any orphans a previously failed run
    # materialized and never swapped in - a plain "delete the old ids" would
    # leave those behind to accumulate one set per failed attempt.
    keep = {chain["corridors"], chain["pieces"], chain["exposure"]}
    superseded = [
        d
        for d in api.list_own_datasets()
        if d["title"] in EXPOSURE_CHAIN_TITLES and d["id"] not in keep
    ]
    # Reverse dependency order: each derives from the one before it, so the
    # children have to go before their parents.
    order = {title: i for i, title in enumerate(EXPOSURE_CHAIN_TITLES)}
    for d in sorted(superseded, key=lambda x: -order[x["title"]]):
        try:
            api.delete_dataset(d["id"], d["title"])
            print(f"  deleted the superseded derived dataset: {d['title']}")
        except httpx.HTTPStatusError as e:
            # Not fatal: the map is already correct, and a leftover dataset
            # shows up in --prune-userdata rather than being silently lost.
            print(
                f"  ! could not delete the superseded {d['title']!r}: {e}",
                file=sys.stderr,
            )
    # The three derived datasets are BRAND NEW, so they carry ingest defaults:
    # a "proprietary" license and no keywords or theme categories. Without this
    # every successful refresh would quietly undo Part 2's catalog work on
    # exactly the datasets whose provenance the exposure map exists to show.
    # This is a terminal maintenance mode, so it never reaches main()'s pass.
    print("\nRe-enriching the rebuilt chain's catalog metadata...")
    enrich_showcase_metadata(api)

    # The context layer's hatch and the map's legend/notes live in the styling
    # pass, which is idempotent - run it so the rebuilt map matches a fresh one.
    apply_showcase_styling(api)
    return 0


def _showcase_dataset_titles() -> set[str]:
    """Every dataset title this seeder creates, has created, or renames through.

    Used only to decide whether an ADMIN-owned dataset is recognised content or
    a stray worth reporting. Deliberately generous: over-recognising something
    just leaves it out of a report, while under-recognising it would put a
    hand-uploaded dataset on a list that reads like a deletion candidate.
    """
    titles = set(SHOWCASE_METADATA) | set(PINNED_DATASET_TITLES) | set(RETIRED_DATASETS)
    titles |= {QUAKES_TITLE, QUAKES_TITLE_LEGACY, QUAKES_HEAT_LEGACY_TITLE}
    titles |= {STATES_TITLE, STATES_TITLE_LEGACY, "Private Embed Demo - VIP Sites"}
    for _description, members in COLLECTIONS.values():
        titles |= set(members)
    return titles | (cambridge.DATASET_TITLES if cambridge else set())


# The seeder also makes datasets whose titles carry a per-item suffix: one per
# swissALTI3D DEM tile (~62) and one per imported Sentinel-2 scene.
_SHOWCASE_TITLE_PREFIXES = ("swissALTI3D 2m ", "Sentinel-2 TCI ")


def _showcase_map_names() -> set[str]:
    """Every map name this seeder creates or has created."""
    names = {
        "Restless Earth",
        "Manhattan: A Century of Skyline",
        HURRICANE_MAP,
        EXPOSURE_MAP,
        DASHBOARD_MAP,
        SKYLINE_DASHBOARD_MAP,
        "Everything That Fell From the Sky",
        "The Matterhorn in 3D",
        "New York From Orbit: Sentinel-2 by Reference",
        "Private Embed Demo",
    } | set(RETIRED_MAPS) | {legacy for _, legacy in LEGACY_MAP_NAMES}
    # The pinned names are folded in separately, so one of them can
    # never read as a stray if the literals above are ever edited apart from
    # PINNED_MAP_NAMES.
    return names | set(PINNED_MAP_NAMES) | (cambridge.MAP_NAMES if cambridge else set())


def _classify_userdata(api: Api, known_maps: set, recognised) -> dict:
    """Sort every map and dataset on the instance into the prune buckets.

    Separated from the reporting so the RULE is readable on its own - which
    matters more here than anywhere else in this file, because the difference
    between two of these buckets is the difference between deleting a
    visitor's upload and deleting the operator's.

    Ownership decides, with one override: the externally pinned maps and
    datasets are pulled out FIRST and land in their own buckets whoever owns
    them, so no later branch can reach them.
    """
    foreign_maps, stray_maps, ownerless_maps = [], [], []
    pinned_maps, pinned_map_impostors = [], []
    for m in api.list_all_maps():
        if m.get("name") in PINNED_MAP_ALIASES:
            # First, whoever owns it, for the same reason as the
            # pinned datasets below - the examples address these by the uuid
            # this seeder minted, and one of them by share token, so the ROW
            # has to survive. A name is no more proof of identity than a title
            # is, so a copy under another account is kept as well and reported
            # apart, rather than hiding among the real four.
            if m.get("created_by_username") == api.username:
                pinned_maps.append(m)
            else:
                pinned_map_impostors.append(m)
        # A NULL owner is not evidence of anything. Both Map.created_by and
        # Record.created_by are ON DELETE SET NULL, so deleting a user strips
        # ownership from everything they made and leaves it looking exactly
        # like someone else's content to a "not mine" test. Deleting on that
        # signal would destroy an operator's own work the moment their account
        # was removed, which is the one outcome this command must never
        # produce. Reported and kept, for a person to decide.
        elif m.get("created_by_username") is None:
            ownerless_maps.append(m)
        elif m.get("created_by_username") != api.username:
            foreign_maps.append(m)
        elif m.get("name") not in known_maps:
            stray_maps.append(m)

    foreign_datasets, stray_datasets, pinned, pinned_impostors = [], [], [], []
    ownerless_datasets = []
    for d in api.list_all_datasets():
        if d.get("title") in PINNED_DATASET_TITLES:
            # Never in the delete set, whoever owns it. A title is not proof of
            # identity though: titles are explicitly non-unique here, so a
            # visitor can upload something called "NYC Subway Lines (MTA)" and
            # inherit the exemption. Keeping it is still the right default -
            # deleting the real one breaks an external reference, and the cost
            # of keeping a squatter is that it survives a cleanup - but it is
            # reported separately so it cannot hide among the genuine three.
            if d.get("created_by") == api.user_id:
                pinned.append(d)
            else:
                pinned_impostors.append(d)
        elif d.get("created_by") is None:
            # Same reasoning as the maps above: ownerless is unknown, not
            # foreign.
            ownerless_datasets.append(d)
        elif d.get("created_by") != api.user_id:
            foreign_datasets.append(d)
        elif not recognised(d.get("title", "")):
            stray_datasets.append(d)

    return {
        "foreign_maps": foreign_maps,
        "stray_maps": stray_maps,
        "ownerless_maps": ownerless_maps,
        "pinned_maps": pinned_maps,
        "pinned_map_impostors": pinned_map_impostors,
        "foreign_datasets": foreign_datasets,
        "stray_datasets": stray_datasets,
        "ownerless_datasets": ownerless_datasets,
        "pinned": pinned,
        "pinned_impostors": pinned_impostors,
    }


def _report_pinned_maps(pinned_maps: list, impostors: list) -> None:
    """The pinned-map half of the prune report.

    Its own function so prune_userdata does not grow two more loops for a rule
    _classify_userdata has already applied. Owner is printed for the impostors
    only: for the real four it is always the seeder, and saying so on every
    line would bury the one row that needs a person.
    """
    print(f"\n  externally pinned maps, hard-kept: {len(pinned_maps)}")
    for m in pinned_maps:
        print(f"    = {m.get('name')!r}")
    if impostors:
        print(
            f"\n  !! kept, but NOT the seeder's: {len(impostors)} map(s) carry a "
            "pinned name while belonging to another account. The examples link "
            "the seeder's ids, so keeping these frees nothing - review by hand:"
        )
        for m in impostors:
            owner = m.get("created_by_username") or "?"
            print(f"    ? {m.get('name')!r}  (owner: {owner})")


def prune_userdata(api: Api, execute: bool = False) -> int:
    """Report - and with --execute, delete - content this seeder did not create.

    DRY RUN BY DEFAULT. `--prune-userdata` prints the report and deletes
    nothing; `--prune-userdata --execute` performs it. The dry run is the
    normal way to use this, and the flag pair exists because the delete set is
    computed from live ownership data that nobody can eyeball in advance.

    What the sets mean, and why ownership rather than titles decides:

    * OTHER USERS' maps and datasets are the delete set. On a public demo these
      are visitor uploads, and a title tells you nothing about them.
    * ADMIN-owned content the seeder does not recognise is reported as a stray
      and KEPT. The live demo carries hand-uploaded datasets that predate this
      script, and deleting one because this file has never heard of it is
      exactly the accident this split prevents.
    * Pinned MAPS are hard-kept whoever owns them: PINNED_MAP_NAMES, which the
      examples repo deep-links by uuid and embeds by share token. Deleting one
      breaks a published page in a way nothing in this repo can see.
    * Pinned datasets are hard-kept whoever owns them: PINNED_DATASET_TITLES,
      referenced from outside this repo by id or by the table name their title
      derives.
    * Collections are reported only, never deleted - a collection is a label
      over datasets, so deleting one destroys curation while freeing nothing.

    Maps are deleted before datasets: a map layer is a live reference to a
    dataset, and the dataset delete fails while one exists.
    """
    mode = "DELETING" if execute else "DRY RUN - deleting nothing"
    print(f"\n[prune-userdata] {mode}")
    print(f"  seeder account: {api.username} ({api.user_id})")

    known_datasets = _showcase_dataset_titles()
    known_maps = _showcase_map_names()

    def recognised(title: str) -> bool:
        return title in known_datasets or title.startswith(_SHOWCASE_TITLE_PREFIXES)

    buckets = _classify_userdata(api, known_maps, recognised)
    foreign_maps = buckets["foreign_maps"]
    stray_maps = buckets["stray_maps"]
    foreign_datasets = buckets["foreign_datasets"]
    stray_datasets = buckets["stray_datasets"]
    pinned_hits = buckets["pinned"]
    pinned_impostors = buckets["pinned_impostors"]
    pinned_maps = buckets["pinned_maps"]
    pinned_map_impostors = buckets["pinned_map_impostors"]
    ownerless_maps = buckets["ownerless_maps"]
    ownerless_datasets = buckets["ownerless_datasets"]

    def report(label, rows, key, owner_key):
        print(f"\n  {label}: {len(rows)}")
        for r in rows[:50]:
            print(f"    - {r.get(key)!r}  (owner: {r.get(owner_key) or '?'})")
        if len(rows) > 50:
            print(f"    ... and {len(rows) - 50} more")

    report(
        "maps owned by other users (delete set)",
        foreign_maps,
        "name",
        "created_by_username",
    )
    report(
        "datasets owned by other users (delete set)",
        foreign_datasets,
        "title",
        "created_by",
    )
    report(
        "admin-owned maps not in the showcase set (kept)",
        stray_maps,
        "name",
        "created_by_username",
    )
    report("admin-owned strays (kept)", stray_datasets, "title", "created_by")
    report(
        "maps with no owner - creator account deleted (kept, review by hand)",
        ownerless_maps,
        "name",
        "created_by_username",
    )
    report(
        "datasets with no owner - creator account deleted (kept, review by hand)",
        ownerless_datasets,
        "title",
        "created_by",
    )

    _report_pinned_maps(pinned_maps, pinned_map_impostors)

    # Ownership is still worth SHOWING for the expected-foreign pins: they are
    # trusted, but a cleanup audit that never mentions a kept dataset belongs
    # to another account would be hiding the one fact the pin class encodes.
    # A NULL owner is a deleted creator account, not a
    # visitor - label it as the unknown it is instead of calling it expected.
    # It stays hard-kept either way; only the words change.
    pinned_foreign = [
        d for d in pinned_hits if d.get("created_by") not in (api.user_id, None)
    ]
    pinned_ownerless = [d for d in pinned_hits if d.get("created_by") is None]
    print(f"\n  externally pinned, hard-kept: {len(pinned_hits)}")
    for d in pinned_hits:
        owner = d.get("created_by")
        if owner is None:
            print(f"    = {d.get('title')!r}  (ownerless - creator account deleted)")
        elif owner != api.user_id:
            print(f"    = {d.get('title')!r}  (visitor-owned - expected for this title)")
        else:
            print(f"    = {d.get('title')!r}")
    if pinned_impostors:
        print(
            f"\n  !! kept, but NOT the seeder's: {len(pinned_impostors)} dataset(s) "
            "carry a pinned title while belonging to another account. Titles are "
            "not unique, so these inherited the exemption. Review them by hand:"
        )
        for d in pinned_impostors:
            print(f"    ? {d.get('title')!r}  (owner: {d.get('created_by') or '?'})")

    showcase_collections = (
        set(COLLECTIONS) | set(RETIRED_COLLECTIONS) | {CAMBRIDGE_COLLECTION}
    )
    other_collections = [
        n for n in api.collections_by_name() if n not in showcase_collections
    ]
    print(
        f"\n  non-showcase collections (reported only, never deleted): {len(other_collections)}"
    )
    for n in other_collections:
        print(f"    ? {n!r}")

    if not execute:
        print(
            f"\n  SUMMARY (dry run): would delete {len(foreign_maps)} maps and "
            f"{len(foreign_datasets)} datasets; would keep {len(stray_maps)} "
            f"admin-owned maps, {len(stray_datasets)} admin-owned strays, "
            f"{len(pinned_maps) + len(pinned_map_impostors)} pinned maps and "
            f"{len(pinned_hits) + len(pinned_impostors)} pinned-title datasets "
            f"({len(pinned_foreign)} expected visitor-owned, "
            f"{len(pinned_ownerless)} ownerless, "
            f"{len(pinned_impostors)} impostors) and "
            f"{len(ownerless_maps) + len(ownerless_datasets)} ownerless items. "
            "Nothing was deleted. "
            "Re-run with --execute to perform it."
        )
        return 0

    deleted_maps = deleted_datasets = 0
    errors = 0
    for m in foreign_maps:
        try:
            api.delete_map(m["id"])
            deleted_maps += 1
        except httpx.HTTPStatusError as e:
            print(f"  ! could not delete map {m.get('name')!r}: {e}", file=sys.stderr)
            errors += 1
    for d in foreign_datasets:
        try:
            api.delete_dataset(d["id"], d["title"])
            deleted_datasets += 1
        except httpx.HTTPStatusError as e:
            print(
                f"  ! could not delete dataset {d.get('title')!r}: {e}", file=sys.stderr
            )
            errors += 1
    print(
        f"\n  SUMMARY: deleted {deleted_maps}/{len(foreign_maps)} maps and "
        f"{deleted_datasets}/{len(foreign_datasets)} datasets; kept "
        f"{len(stray_maps)} admin-owned maps, {len(stray_datasets)} admin-owned "
        f"strays, {len(pinned_maps) + len(pinned_map_impostors)} pinned maps, "
        f"{len(pinned_hits) + len(pinned_impostors)} pinned-title "
        f"datasets ({len(pinned_foreign)} expected visitor-owned, "
        f"{len(pinned_ownerless)} ownerless, "
        f"{len(pinned_impostors)} impostors) and "
        f"{len(ownerless_maps) + len(ownerless_datasets)} ownerless items. "
        f"{errors} error(s)."
    )
    return 1 if errors else 0


# --- showcase builders -----------------------------------------------------------


def build_catalog(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """Catalog-only datasets - no maps. These exist to fuel the AI demos:

    * World Countries: rich numeric/categorical columns for AI add_layer /
      query_data ("GDP of Japan?", "color countries by income group").
    * NY income by county: the scripted AI-styling canvas - ask the AI to
      build the choropleth live instead of shipping a static one.
    * Admin-1 states/provinces committed SUMMARY-LESS: raw material for the
      AI metadata-generation demo.
    * Rivers + lakes: the water/hydrology searches every GIS user types first.
    """
    print("\n[catalog] AI-demo + search-breadth datasets (no maps)")
    by_title = api.datasets_by_title()

    def countries_bytes() -> bytes:
        fc = json.loads(fetch(NE_COUNTRIES))
        keep = [
            "NAME",
            "NAME_LONG",
            "POP_EST",
            "GDP_MD",
            "CONTINENT",
            "SUBREGION",
            "ECONOMY",
            "INCOME_GRP",
            "ISO_A3",
        ]
        for feat in fc["features"]:
            p = feat["properties"]
            feat["properties"] = {k: p.get(k) for k in keep}
        return json.dumps(fc).encode()

    _get_or_ingest(
        api,
        by_title,
        "World Countries (Natural Earth 1:50m)",
        "world_countries.geojson",
        countries_bytes,
        "All world countries with population, GDP, economy class and income "
        "group. Source: Natural Earth admin-0, 1:50m (public domain).",
        force=force,
    )
    _get_or_ingest(
        api,
        by_title,
        "New York Median Household Income by County",
        "ny_income.geojson",
        lambda: fetch(USDA_INCOME),
        INCOME_SUMMARY,
        force=force,
    )
    # Water/hydrology terms (water, water bodies, rivers, lakes,
    # hydrology) were the top zero-result organic searches on the public demo,
    # and the README's own `q=hydrology` curl returned nothing - the showcase
    # had no aquatic data at all. Both files are ~800 KB and public domain.
    _get_or_ingest(
        api,
        by_title,
        "World Rivers & Lake Centerlines (Natural Earth 1:50m)",
        "world_rivers.geojson",
        lambda: fetch(NE_RIVERS),
        "Major rivers and lake centerlines worldwide - the global surface "
        "hydrology network, named and scale-ranked. Source: Natural Earth "
        "1:50m (public domain).",
        force=force,
    )
    _get_or_ingest(
        api,
        by_title,
        "World Lakes & Reservoirs (Natural Earth 1:50m)",
        "world_lakes.geojson",
        lambda: fetch(NE_LAKES),
        "Lakes and reservoirs worldwide - named inland water bodies with "
        "scale rank. Source: Natural Earth 1:50m (public domain).",
        force=force,
    )
    ensure_states_dataset(api, by_title, force)
    return "(catalog)"


def ensure_states_dataset(api: Api, by_title: dict, force: bool = False) -> None:
    """The Natural Earth states and provinces, under the title that names them.

    The 1:50m file subdivides nine countries, so the title says so. An
    instance seeded under the old, world-wide title keeps its dataset id and
    takes the new title in place.
    """
    states, under_legacy = _find_under_either_title(
        by_title, STATES_TITLE, STATES_TITLE_LEGACY
    )
    if force or states is None:
        print("  ingesting Natural Earth states and provinces...")
        api.ingest_geojson(
            "world_admin1.geojson",
            fetch(NE_ADMIN1),
            STATES_TITLE,
            STATES_SUMMARY,
        )
        return
    print(f"  [reuse] {STATES_TITLE}")
    if under_legacy:
        _adopt_title(api, by_title, states, STATES_TITLE, STATES_TITLE_LEGACY)


def build_restless_earth(
    api: Api, force: bool = False, with_oceans: bool = True, force_pinned: bool = False
) -> str:
    """The world hero: quakes + eruptions + plate boundaries + exposed cities,
    on the actual relief of the planet.

    Style-spec notes (all verified live):
      * zoom+data composite expressions (interpolate-by-zoom whose outputs are
        step-by-property) scale circles smoothly from world to city view.
      * M7+ quakes get a white highlight ring via a step on circle-stroke-*.
      * The plate boundaries render as TWO layers off ONE dataset, split by
        per-layer `filter`: colliding boundaries solid, spreading/sliding
        boundaries dashed (line-dasharray).
      * The volcano layer's `filter` keeps the full 900-eruption dataset
        Ask-AI-queryable while the MAP shows only the consequential ones.
      * Heatmap + relief stay OUT of the legend (context layers).
      * ETOPO is PATCHed is_dem=false so the server-side colormap + stretch
        applies (DEM-flagged rasters render terrainrgb and ignore colormaps).
    """
    name = "Restless Earth"
    print("\n[restless] Restless Earth (quakes + volcanoes + plates + relief)")
    by_title = api.datasets_by_title()

    # --- earthquakes (one dataset, drawn as circles and as a heatmap) ----------
    # Read from the LIVE USGS service.
    #
    # Bound BEFORE the map-exists skip below, exactly the way build_meteorites
    # heals its dataset ahead of its own skip, and for a sharper reason. Every
    # instance that matters already HAS this map, so a conversion sitting after
    # the skip would run on a fresh instance and never on the live demo - the
    # one place the upgrade is for. It would also deadlock the escape hatch:
    # --refresh-quakes refuses an upload-origin dataset and tells the operator
    # to run a normal seed, and that seed would take the early return.
    quakes_ds = ensure_quake_datasets(api, by_title)

    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force, " (quake bindings brought current)")

    # --- plate boundaries ------------------------------------------------------
    plates_title = "Tectonic Plate Boundaries (PB2002)"

    def plates_bytes() -> bytes:
        fc = json.loads(fetch(PB2002_STEPS))
        # Collapse the 7 Bird (2003) step classes into 4 story-level types;
        # subduction zones stay their own class (that is where megaquakes live).
        type_of = {
            "SUB": "subduction zone",
            "OCB": "convergent",
            "CCB": "convergent",
            "OSR": "divergent",
            "CRB": "divergent",
            "OTF": "transform",
            "CTF": "transform",
        }
        for feat in fc["features"]:
            p = feat["properties"]
            cls = p.get("STEPCLASS")
            feat["properties"] = {
                "boundary": p.get("PLATEBOUND"),
                "boundary_type": type_of.get(cls, "other"),
                "class_code": cls,
                "velocity_mm_yr": p.get("VELOCITYLE"),
            }
        return json.dumps(fc).encode()

    plates_ds = _get_or_ingest(
        api,
        by_title,
        plates_title,
        "plate_boundaries.geojson",
        plates_bytes,
        "Tectonic plate boundary segments classified as subduction zone, "
        "convergent, divergent or transform, with relative plate velocity "
        "(mm/yr). Source: Peter Bird (2003) PB2002 via Nordpil (open data).",
        force=force,
    )

    # --- major cities ------------------------------------------------------------
    cities_title = "World Major Cities (500k+)"

    def cities_bytes() -> bytes:
        fc = json.loads(fetch(NE_PLACES))
        feats = []
        for feat in fc["features"]:
            p = feat["properties"]
            pop = p.get("POP_MAX") or p.get("pop_max") or 0
            if not isinstance(pop, (int, float)) or pop < 500000:
                continue
            fcla = p.get("FEATURECLA") or p.get("featurecla") or ""
            feats.append(
                {
                    "type": "Feature",
                    "properties": {
                        "name": p.get("NAME") or p.get("name"),
                        "country": p.get("ADM0NAME") or p.get("adm0name"),
                        "pop_max": pop,
                        "is_capital": fcla.startswith("Admin-0 capital"),
                        "timezone": p.get("TIMEZONE") or p.get("timezone"),
                    },
                    "geometry": feat["geometry"],
                }
            )
        return json.dumps({"type": "FeatureCollection", "features": feats}).encode()

    cities_ds = _get_or_ingest(
        api,
        by_title,
        cities_title,
        "world_major_cities.geojson",
        cities_bytes,
        "Cities with 500k+ inhabitants: name, country, population, capital "
        "flag and timezone. Slimmed from Natural Earth populated places "
        "1:50m (public domain).",
        force=force,
    )

    # --- volcanic eruptions -------------------------------------------------------
    volcano_title = "Significant Volcanic Eruptions (NCEI, 4360 BC-present)"

    def volcano_bytes() -> bytes:
        data, n = volcano_feed()
        print(f"  ({n} eruptions from NCEI)")
        return data

    volcano_ds = _get_or_ingest(
        api,
        by_title,
        volcano_title,
        "significant_eruptions.geojson",
        volcano_bytes,
        "Volcanic eruptions since 4360 BC that caused deaths or major damage, "
        "reached VEI 6+, or triggered a tsunami/quake: year, VEI, deaths, "
        "damage and volcano morphology. Source: NOAA NCEI Significant "
        "Volcanic Eruptions Database (public domain).",
        force=force,
    )

    # --- ETOPO 2022 global relief (optional; worker-side ~466 MB download) --------
    etopo_ds = None
    etopo_title = "ETOPO 2022 Global Relief (60 arc-second)"
    if with_oceans:
        if not force and etopo_title in by_title:
            print("  [reuse] ETOPO 2022 global relief")
            etopo_ds = by_title[etopo_title]
        else:
            print("  registering ETOPO 2022 via manifest (server pulls ~466 MB)...")
            results = api.manifest_apply(
                {
                    "manifest_version": "1",
                    "catalog": {"title": "ETOPO 2022 Global Relief"},
                    "datasets": [
                        {
                            "key": "etopo-2022-60s",
                            "title": etopo_title,
                            "sources": [
                                {
                                    "type": "raster_cog",
                                    "uri": ETOPO_2022,
                                    "format": "geotiff",
                                }
                            ],
                            "metadata": {
                                "crs": "EPSG:4326",
                                "organization": "NOAA NCEI",
                                "license": "US public domain (cite NOAA NCEI)",
                                # Recorded on the ingest job's manifest
                                # metadata, which is where a required source
                                # credit belongs in the provenance trail. Note
                                # it does NOT reach the viewer today: the
                                # backend stores it as job_metadata
                                # ["manifest_attribution"] and no map-layer
                                # response carries an attribution field, so
                                # nothing renders it over the tiles yet.
                                "attribution": "NOAA NCEI",
                                "tags": ["bathymetry", "relief", "etopo", "global"],
                            },
                            # "published" -> visibility public + record_status
                            # published; "ready" would leave the dataset
                            # PRIVATE and block publishing any map layering it.
                            "publication": {"intent": "published"},
                        }
                    ],
                    "dry_run": False,
                }
            )
            res = results[0] if results else {}
            if res.get("action") == "error":
                raise RuntimeError(f"ETOPO manifest failed: {res.get('message')}")
            if res.get("job_id"):
                etopo_ds = api.poll(res["job_id"], timeout=2400)["dataset_id"]
            else:
                etopo_ds = res.get("dataset_id")
        if etopo_ds:
            # Single-band elevation may be auto-flagged is_dem on ingest, and
            # colormap/stretch do NOT apply to DEMs - force it off so the
            # viridis relief render engages. Also force public/published: this
            # heals instances that ingested ETOPO under an intent:"ready"
            # manifest (which left it private and blocked map publishing).
            api.patch_dataset(
                etopo_ds,
                is_dem=False,
                visibility="public",
                record_status="published",
            )

    # --- the map --------------------------------------------------------------------
    map_id = api.create_map(name, MAP_DESCRIPTIONS[name])

    def mag_step(v0, v1, v2, v3):
        return ["step", ["to-number", ["get", "mag"], 0], v0, 5.0, v1, 6.0, v2, 7.0, v3]

    # Magnitude double-encoded: size AND color (the ramp deliberately matches
    # the heatmap stops so the two quake layers read as one visual system).
    quake_colors = ["#fecc5c", "#fd8d3c", "#f03b20", "#bd0026"]
    api.add_layer(
        map_id,
        {
            "dataset_id": quakes_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "Earthquakes (last 30 days, by magnitude)",
            "paint": {
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    1.2,
                    mag_step(2.5, 4.5, 7, 11),
                    6,
                    mag_step(5, 9, 14, 22),
                ],
                "circle-color": mag_step(*quake_colors),
                "circle-opacity": 0.9,
                "circle-stroke-color": mag_step(
                    "#7f1d1d", "#7f1d1d", "#7f1d1d", "#ffffff"
                ),
                "circle-stroke-width": mag_step(0.4, 0.4, 0.6, 1.5),
            },
            "style_config": {
                "mode": "graduated",
                "column": "mag",
                "ramp": "YlOrRd",
                "target": "radius",
                "method": "manual",
                "breaks": [5.0, 6.0, 7.0],
                "sizes": [3, 5, 8, 12],
                "colors": quake_colors,
                "sizeLabel": "Magnitude",
            },
            # Service column vocabulary: every refresh rebuilds column_info
            # from the service, so these names are the permanent ones.
            "popup_config": QUAKE_POPUP_CONFIG,
        },
    )
    # Volcanoes: white-hot vents with an ember ring, sized by VEI. The layer
    # FILTER shows only consequential eruptions (VEI>=4 or 100+ deaths) while
    # the full 900-event dataset stays Ask-AI-queryable.
    api.add_layer(
        map_id,
        {
            "dataset_id": volcano_ds,
            "sort_order": 1,
            "opacity": 1.0,
            "display_name": "Major eruptions (VEI 4+ or 100+ deaths)",
            "filter": [
                "any",
                [">=", ["to-number", ["get", "vei"], 0], 4],
                [">=", ["to-number", ["get", "deaths"], 0], 100],
            ],
            "paint": {
                "circle-radius": [
                    "step",
                    ["to-number", ["get", "vei"], 0],
                    3.2,
                    5,
                    4.5,
                    6,
                    6.5,
                    7,
                    9,
                ],
                "circle-color": "#fff7ed",
                "circle-opacity": 0.95,
                "circle-stroke-color": "#ea580c",
                "circle-stroke-width": 1.6,
            },
            "style_config": VOLCANO_SIZE_STYLE,
            "popup_config": {
                "enabled": True,
                "expression": "{name} - {year_label}",
                "visible_fields": [
                    "vei",
                    "deaths",
                    "damage_musd",
                    "country",
                    "morphology",
                ],
            },
        },
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": cities_ds,
            "sort_order": 2,
            "opacity": 1.0,
            "display_name": "Major cities (by population)",
            "paint": {
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    1.5,
                    [
                        "step",
                        ["to-number", ["get", "pop_max"], 0],
                        1.6,
                        1000000,
                        2.8,
                        5000000,
                        4.5,
                        10000000,
                        6.5,
                    ],
                    6,
                    [
                        "step",
                        ["to-number", ["get", "pop_max"], 0],
                        3.5,
                        1000000,
                        6,
                        5000000,
                        9,
                        10000000,
                        13,
                    ],
                ],
                # Soft-edged silver "city lights" on the dark basemap.
                "circle-color": "#e2e8f0",
                "circle-blur": 0.35,
                "circle-opacity": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    1.5,
                    [
                        "case",
                        [">=", ["to-number", ["get", "pop_max"], 0], 5000000],
                        0.95,
                        0.55,
                    ],
                    4,
                    0.95,
                ],
                "circle-stroke-color": "#0b0f14",
                "circle-stroke-width": 0.5,
            },
            "style_config": {
                "mode": "graduated",
                "column": "pop_max",
                "ramp": "YlOrRd",
                "target": "radius",
                "method": "manual",
                "breaks": [1000000, 5000000, 10000000],
                "sizes": [1.6, 2.8, 4.5, 6.5],
                "sizeLabel": "Population",
            },
            # Zoom-gated name labels: nothing at world view, silver labels once
            # regional zoom gives them room (collision culling handles density).
            "label_config": CITY_LABEL_CONFIG,
            "popup_config": {
                "enabled": True,
                "expression": "{name}",
                "visible_fields": ["country", "pop_max", "is_capital"],
            },
        },
    )

    # Plate boundaries: ONE dataset, TWO layers split by per-layer filter -
    # solid lines where plates collide, dashed where they spread or slide.
    def btype_width(sub, rest):
        return ["match", ["get", "boundary_type"], "subduction zone", sub, rest]

    api.add_layer(
        map_id,
        {
            "dataset_id": plates_ds,
            "sort_order": 3,
            "opacity": 1.0,
            "display_name": "Colliding boundaries (solid)",
            "filter": [
                "in",
                ["get", "boundary_type"],
                ["literal", ["subduction zone", "convergent"]],
            ],
            "paint": {
                "line-color": [
                    "case",
                    ["==", ["get", "boundary_type"], None],
                    "#94a3b8",
                    [
                        "match",
                        ["get", "boundary_type"],
                        "subduction zone",
                        "#e879f9",
                        "convergent",
                        "#c084fc",
                        "#94a3b8",
                    ],
                ],
                "line-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    1,
                    btype_width(1.6, 0.9),
                    6,
                    btype_width(3.2, 1.8),
                ],
                "line-opacity": 0.85,
                "line-blur": 0.4,
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            "style_config": {
                "mode": "categorical",
                "column": "boundary_type",
                "ramp": "Dark2",
                "categories": [
                    {
                        "value": "subduction zone",
                        "color": "#e879f9",
                        "label": "Subduction zone",
                    },
                    {"value": "convergent", "color": "#c084fc", "label": "Convergent"},
                ],
            },
            "popup_config": {
                "enabled": True,
                "expression": "{boundary} plate boundary",
                "visible_fields": ["boundary_type", "velocity_mm_yr"],
            },
        },
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": plates_ds,
            "sort_order": 4,
            "opacity": 1.0,
            "display_name": "Spreading & sliding boundaries (dashed)",
            "filter": [
                "in",
                ["get", "boundary_type"],
                ["literal", ["divergent", "transform"]],
            ],
            "paint": {
                "line-color": [
                    "case",
                    ["==", ["get", "boundary_type"], None],
                    "#94a3b8",
                    [
                        "match",
                        ["get", "boundary_type"],
                        "divergent",
                        "#4ade80",
                        "transform",
                        "#22d3ee",
                        "#94a3b8",
                    ],
                ],
                "line-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    1,
                    1.0,
                    6,
                    2.0,
                ],
                "line-dasharray": [2.2, 1.6],
                "line-opacity": 0.85,
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            "style_config": {
                "mode": "categorical",
                "column": "boundary_type",
                "ramp": "Dark2",
                "categories": [
                    {
                        "value": "divergent",
                        "color": "#4ade80",
                        "label": "Divergent (ridge/rift)",
                    },
                    {
                        "value": "transform",
                        "color": "#22d3ee",
                        "label": "Transform fault",
                    },
                ],
            },
            "popup_config": {
                "enabled": True,
                "expression": "{boundary} plate boundary",
                "visible_fields": ["boundary_type", "velocity_mm_yr"],
            },
        },
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": quakes_ds,
            "sort_order": 5,
            "opacity": 1.0,
            "display_name": "Quake intensity (heatmap)",
            "show_in_legend": False,
            "paint": {
                "heatmap-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    0,
                    15,
                    3,
                    30,
                    6,
                    50,
                ],
                "heatmap-weight": QUAKE_HEATMAP_WEIGHT,
                "heatmap-intensity": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    0,
                    0.9,
                    6,
                    2,
                ],
                "heatmap-opacity": 0.7,
                "heatmap-color": [
                    "interpolate",
                    ["linear"],
                    ["heatmap-density"],
                    0,
                    "rgba(0,0,0,0)",
                    0.2,
                    "#ffffb2",
                    0.4,
                    "#fecc5c",
                    0.6,
                    "#fd8d3c",
                    0.8,
                    "#f03b20",
                    1.0,
                    "#bd0026",
                ],
            },
            "style_config": {
                "mode": "graduated",
                "column": "",
                "ramp": "YlOrRd",
                "render_mode": "heatmap",
                "builder": {"heatmap_ramp": "YlOrRd"},
            },
        },
    )
    if etopo_ds:
        api.add_layer(
            map_id,
            {
                "dataset_id": etopo_ds,
                "sort_order": 6,
                "opacity": 0.55,
                "display_name": "Global relief (ETOPO 2022)",
                "show_in_legend": False,
                "layer_type": "raster_geolens",
                # Server-side single-band styling: the '_'-prefixed builder
                # aliases are moved into style_config.builder on save and drive
                # colormap_name/stretch on the Titiler tile URL.
                "paint": {
                    "_colormap": "viridis",
                    "_stretch": "percentile",
                    "_pmin": 2,
                    "_pmax": 98,
                },
                "style_config": {"builder": {}},
            },
        )
    api.set_view(
        map_id,
        visibility="public",
        center_lng=150,
        center_lat=5,
        zoom=1.6,
        pitch=0,
        bearing=0,
        basemap_style="openfreemap-dark",
        show_basemap_labels=True,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


def manhattan_buildings_layer(buildings_ds: str, sort_order: int) -> dict:
    """The 3D buildings layer: extruded to surveyed roof height, colored by era.

    Shared by the Manhattan map and the skyline dashboard map.
    """
    # Era color: brick -> deco amber -> midcentury steel -> glass. The
    # extrusion companion takes its color from paint.fill-color, so the era
    # ramp carries into 3D automatically. Categorical era STRINGS (not year
    # breaks): the graduated legend abbreviates numbers (1900 -> "1.9K").
    eras = [
        ("Pre-1900", "#7c2d12"),  # brick
        ("1900-1929", "#b45309"),
        ("1930-1949", "#d97706"),  # deco
        ("1950-1979", "#94a3b8"),  # steel
        ("1980-1999", "#60a5fa"),  # blue glass
        ("2000-2014", "#22d3ee"),
        ("2015+", "#a5f3fc"),  # ice glass
    ]
    era_match: list = ["match", ["get", "era"]]
    for era_value, era_color in eras:
        era_match += [era_value, era_color]
    era_match.append("#334155")  # Unknown
    return {
        "dataset_id": buildings_ds,
        "sort_order": sort_order,
        "opacity": 1.0,
        "display_name": "Buildings (3D height, colored by era)",
        "layout": {"_minzoom": 12},
        "paint": {
            "fill-color": [
                "case",
                ["==", ["get", "era"], None],
                "#334155",
                era_match,
            ],
            "fill-opacity": 0.92,
        },
        "style_config": {
            "mode": "categorical",
            "column": "era",
            "ramp": "Plasma",
            "categories": [{"value": v, "color": c, "label": v} for v, c in eras],
            "builder": {
                "height_column": "height_roof",
                "height_scale": 0.3048,  # feet -> meters
                "extrusion_min_zoom": 13,
                "extrusion_opacity": 0.92,
                "stroke_disabled": True,
            },
        },
        "popup_config": {
            "enabled": True,
            "expression": "{title}",
            "visible_fields": [
                "construction_year",
                "height_roof",
                "ground_elevation",
                "feature_code",
            ],
        },
    }


def build_manhattan(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """The city hero: 3D extrusion at TRUE surveyed height, colored by
    construction ERA (height carries the form, color carries the story), over
    the subway in official MTA route colors with ADA-coded stations.

    * Stations fade in past ~z12.5 via zoom-interpolated circle-opacity so
      the city view stays clean.
    * Buildings start at z12 (layout._minzoom): below it their tiles run to
      0.7-0.8 MB each for footprints too small to read.
    * Socrata serialises numbers as strings - height_roof, construction_year
      and the stations' ada flag are all coerced before upload.
    * Era is a precomputed STRING column: the graduated legend abbreviates
      numeric breaks (1900 -> "1.9K"), so year breaks are unreadable there.
    """
    name = "Manhattan: A Century of Skyline"
    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force)
    print("\n[manhattan] Manhattan (3D by height, colored by era, + subway)")
    by_title = api.datasets_by_title()

    def buildings_bytes() -> bytes:
        fc = json.loads(fetch(NYC_BUILDINGS))
        keep_f = ["height_roof", "ground_elevation", "shape_area"]
        for feat in fc["features"]:
            p = feat["properties"]
            np = {
                "name": p.get("name"),
                "feature_code": p.get("feature_code"),
                "bin": p.get("bin"),
            }
            for k in keep_f:
                v = p.get(k)
                try:
                    np[k] = float(v) if v not in (None, "") else None
                except (TypeError, ValueError):
                    np[k] = None
            try:
                yr = int(float(p.get("construction_year")))
                np["construction_year"] = yr if 1600 <= yr <= 2026 else None
            except (TypeError, ValueError):
                np["construction_year"] = None
            # Precompute the era as a STRING column: the legend's numeric
            # formatter abbreviates graduated breaks (1900 -> "1.9K"), so a
            # year-break graduated legend is unreadable - categorical era
            # strings render verbatim.
            yr = np["construction_year"]
            if yr is None:
                era = "Unknown"
            elif yr < 1900:
                era = "Pre-1900"
            elif yr < 1930:
                era = "1900-1929"
            elif yr < 1950:
                era = "1930-1949"
            elif yr < 1980:
                era = "1950-1979"
            elif yr < 2000:
                era = "1980-1999"
            elif yr < 2015:
                era = "2000-2014"
            else:
                era = "2015+"
            np["era"] = era
            # Popup titles take a single template; precompute a display title
            # since most footprints have no building name.
            np["title"] = np["name"] or (
                f"Built {np['construction_year']}"
                if np["construction_year"]
                else "Building"
            )
            feat["properties"] = np
        # Sanity floor: the bbox normally yields ~22k buildings, but NYC Open
        # Data periodically serves a TRUNCATED snapshot mid-replace (observed
        # 2026-07-04: table capped at exactly 200,000 rows -> 3,887 in-bbox).
        # Fail loudly rather than silently seed (or overwrite) a thin skyline.
        if len(fc["features"]) < 10000:
            raise RuntimeError(
                f"NYC building feed returned only {len(fc['features'])} "
                "features (expected ~22k) - the 5zhs-2jue table is likely a "
                "truncated mid-replace snapshot; re-run the manhattan builder "
                "later"
            )
        return json.dumps(fc).encode()

    buildings_ds = _get_or_ingest(
        api,
        by_title,
        "Manhattan Building Heights",
        "manhattan_skyline.geojson",
        buildings_bytes,
        "NYC building footprints (Lower + Midtown Manhattan) with surveyed "
        "roof heights (feet) and construction year. Source: NYC Open Data "
        "(5zhs-2jue).",
        force=force,
        timeout=600,
    )
    # A --force rebuild against a REUSED pre-2026-07 dataset would miss the new
    # era/title columns; refresh in place if they are absent.
    if "era" not in api.dataset_columns(buildings_ds):
        print("  buildings dataset predates the era-color feed - refreshing...")
        api.reupload_geojson(
            buildings_ds, "manhattan_skyline.geojson", buildings_bytes()
        )

    def subway_lines_bytes() -> bytes:
        fc = json.loads(fetch(MTA_LINES))
        for feat in fc["features"]:
            p = feat["properties"]
            feat["properties"] = {
                "service": p.get("service"),
                "service_name": p.get("service_name"),
            }
        return json.dumps(fc).encode()

    lines_ds = _get_or_ingest(
        api,
        by_title,
        "NYC Subway Lines (MTA)",
        "nyc_subway_lines.geojson",
        subway_lines_bytes,
        "New York City subway service geometries, one feature per service. "
        "Source: MTA via data.ny.gov (open data, attribute MTA).",
        force=force,
    )

    def stations_bytes() -> bytes:
        fc = json.loads(fetch(MTA_STATIONS))
        for feat in fc["features"]:
            p = feat["properties"]
            try:
                ada = int(p.get("ada") or 0)
            except (TypeError, ValueError):
                ada = 0
            feat["properties"] = {
                "stop_name": p.get("stop_name"),
                "daytime_routes": p.get("daytime_routes"),
                "division": p.get("division"),
                "structure": p.get("structure"),
                "borough": p.get("borough"),
                "ada": ada,
            }
        return json.dumps(fc).encode()

    stations_ds = _get_or_ingest(
        api,
        by_title,
        "NYC Subway Stations (MTA)",
        "nyc_subway_stations.geojson",
        stations_bytes,
        "All 496 NYC subway stations with served routes, structure type, "
        "borough and ADA accessibility. Source: MTA via data.ny.gov (open "
        "data, attribute MTA).",
        force=force,
    )

    map_id = api.create_map(
        name,
        "Every building in Lower + Midtown Manhattan extruded to its true "
        "surveyed roof height and colored by when it was built - brick-brown "
        "pre-war, steel-gray mid-century, glass-blue this millennium - with "
        "the subway threading beneath in official MTA colors and ADA-coded "
        "stations. Ask AI: what share of stations are wheelchair-accessible? "
        "Which decade built the tallest towers? Sources: NYC Open Data, MTA.",
    )
    api.add_layer(map_id, manhattan_buildings_layer(buildings_ds, sort_order=2))
    # The route palette comes from the MTA standard, not the source feed.
    # Keep its many entries out of the legend so the building eras stay visible.
    service_match: list = ["match", ["get", "service"]]
    for svc, color in MTA_ROUTE_COLORS.items():
        service_match += [svc, color]
    service_match.append("#808183")
    api.add_layer(
        map_id,
        {
            "dataset_id": lines_ds,
            "sort_order": 1,
            "opacity": 0.95,
            "display_name": "Subway (official MTA colors)",
            "show_in_legend": False,
            "paint": {
                "line-color": [
                    "case",
                    ["==", ["get", "service"], None],
                    "#808183",
                    service_match,
                ],
                "line-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    10,
                    1.2,
                    14,
                    3.2,
                    16,
                    5,
                ],
                "line-opacity": 0.95,
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            "popup_config": {
                "enabled": True,
                "expression": "{service} train - {service_name}",
                "visible_fields": [],
            },
        },
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": stations_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "Stations (green = ADA accessible)",
            "paint": {
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    12.5,
                    2.5,
                    16,
                    5.5,
                ],
                "circle-color": [
                    "match",
                    ["to-number", ["get", "ada"], 0],
                    1,
                    "#22c55e",
                    # ada=2 = partially accessible (e.g. one direction only)
                    2,
                    "#a3e635",
                    "#94a3b8",
                ],
                "circle-stroke-color": "#0b0f14",
                "circle-stroke-width": 1,
                # Stations fade in past ~z12.5 so the city view stays clean.
                "circle-opacity": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    12.3,
                    0,
                    12.9,
                    0.95,
                ],
                "circle-stroke-opacity": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    12.3,
                    0,
                    12.9,
                    1,
                ],
            },
            "style_config": {
                "mode": "categorical",
                "column": "ada",
                "ramp": "Dark2",
                "categories": [
                    {"value": 1, "color": "#22c55e", "label": "ADA accessible"},
                    {
                        "value": 2,
                        "color": "#a3e635",
                        "label": "Partially accessible",
                    },
                    {"value": 0, "color": "#94a3b8", "label": "Not accessible"},
                ],
            },
            "popup_config": {
                "enabled": True,
                "expression": "{stop_name}",
                "visible_fields": [
                    "daytime_routes",
                    "structure",
                    "borough",
                    "ada",
                ],
            },
        },
    )
    api.set_view(
        map_id,
        visibility="public",
        center_lng=-73.978,
        center_lat=40.753,
        zoom=15.0,
        pitch=62,
        bearing=-28,
        basemap_style="openfreemap-dark",
        show_basemap_labels=False,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


def build_city_in_shade(
    api: Api,
    canopy_geojson: str | None = None,
    force: bool = False,
    force_pinned: bool = False,
) -> str:
    """Publish a bounded historical canopy sample and a GeoLens-clipped view."""
    del force, force_pinned
    owned = api.list_own_datasets()
    for title in (CITY_SHADE_SOURCE, CITY_SHADE_WINDOW, CITY_SHADE_RESULT):
        matches = [dataset for dataset in owned if dataset["title"] == title]
        if len(matches) > 1:
            raise RuntimeError(f"ambiguous owned dataset title: {title}")
    maps = [
        item
        for item in api.list_all_maps()
        if item.get("name") == CITY_SHADE_MAP
        and item.get("created_by_username") == api.username
    ]
    if len(maps) > 1:
        raise RuntimeError(f"ambiguous owned map title: {CITY_SHADE_MAP}")
    if maps:
        existing_map = api.get_map(maps[0]["id"])
        if existing_map.get("description") != MAP_DESCRIPTIONS[CITY_SHADE_MAP]:
            raise RuntimeError("City in Shade has an unexpected description")

    by_title = {dataset["title"]: dataset["id"] for dataset in owned}

    def canopy_bytes() -> bytes:
        if not canopy_geojson:
            raise RuntimeError(
                "City in Shade needs --canopy-geojson for its first seed; "
                "run scripts/prepare-showcase-canopy.sh first"
            )
        data = Path(canopy_geojson).read_bytes()
        if hashlib.sha256(data).hexdigest() != CITY_SHADE_GEOJSON_SHA256:
            raise RuntimeError("canopy sample checksum differs from the pinned manifest")
        return data

    source_id = _get_or_ingest(
        api,
        by_title,
        CITY_SHADE_SOURCE,
        "east-village-canopy-change.geojson",
        canopy_bytes,
        "NYC 2010-2017 tree-canopy change polygons, externally clipped to "
        "a bounded East Village rectangle. Class is Gain, Loss, or No Change.",
        timeout=900,
    )
    if api.dataset_feature_count(source_id) != 16_345:
        raise RuntimeError("the City in Shade source does not have 16,345 polygons")
    window = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": "Tompkins Square study window"},
                "geometry": {"type": "Polygon", "coordinates": [CITY_SHADE_WINDOW_RING]},
            }
        ],
    }
    window_id = _get_or_ingest(
        api,
        by_title,
        CITY_SHADE_WINDOW,
        "tompkins-square-study-window.geojson",
        lambda: json.dumps(window).encode(),
        "A rectangular study window near Tompkins Square Park, used as the "
        "polygon mask for the GeoLens clip. It is not an official park boundary.",
    )
    result_id = _get_or_analyze(
        api,
        by_title,
        CITY_SHADE_RESULT,
        source_id,
        "clip",
        "NYC 2010-2017 canopy-change polygons clipped in GeoLens to the "
        "Tompkins Square study window. Inspect the provenance panel for the "
        "source dataset and mask.",
        mask_dataset_id=window_id,
    )

    map_id = maps[0]["id"] if maps else api.create_map(
        CITY_SHADE_MAP, MAP_DESCRIPTIONS[CITY_SHADE_MAP]
    )
    classes = [
        ("Gain", "#167d66"),
        ("Loss", "#bd4a3d"),
        ("No Change", "#82939a"),
    ]
    color = ["match", ["get", "class"]]
    for value, swatch in classes:
        color.extend((value, swatch))
    color.append("rgba(0, 0, 0, 0)")
    wanted = [
        (
            result_id,
            {
                "dataset_id": result_id,
                "sort_order": 1,
                "display_name": "Canopy change in the study window",
                "paint": {
                    "fill-color": color,
                    "fill-opacity": 0.84,
                    "fill-outline-color": "#1f2937",
                },
                "style_config": {
                    "mode": "categorical",
                    "column": "class",
                    "builder": {"strokeDisabled": True},
                    "categories": [
                        {"value": value, "color": swatch, "label": value}
                        for value, swatch in classes
                    ],
                },
                "popup_config": {
                    "enabled": True,
                    "expression": "{class} canopy",
                    "visible_fields": ["class"],
                },
            },
        ),
        (
            window_id,
            {
                "dataset_id": window_id,
                "sort_order": 0,
                "display_name": "Rectangular study window",
                "paint": {
                    "fill-color": "#ffffff",
                    "fill-opacity": 0.02,
                    "fill-outline-color": "#1f2937",
                },
                "style_config": {
                    "builder": {"outlineColor": "#1f2937", "outlineWidth": 2}
                },
                "show_in_legend": False,
            },
        ),
        (
            source_id,
            {
                "dataset_id": source_id,
                "sort_order": 2,
                "display_name": "East Village source subset",
                "visible": False,
                "paint": {"fill-color": color, "fill-opacity": 0.45},
                "style_config": {"builder": {"strokeDisabled": True}},
                "show_in_legend": False,
            },
        ),
    ]
    current = api.get_map(map_id)
    existing = current.get("layers") or []
    if any(
        layer.get("display_name") not in {body["display_name"] for _, body in wanted}
        for layer in existing
    ):
        raise RuntimeError("City in Shade has an unexpected layer; stopping before edits")
    for dataset_id, body in wanted:
        matches = [layer for layer in existing if layer.get("display_name") == body["display_name"]]
        if len(matches) > 1 or (matches and matches[0].get("dataset_id") != dataset_id):
            raise RuntimeError(f"ambiguous or changed layer: {body['display_name']}")
        if not matches:
            api.add_layer(map_id, body)
    if not maps or (
        current.get("visibility") == "private"
        and all(current.get(key) is None for key in ("center_lng", "center_lat", "zoom"))
    ):
        api.set_view(
            map_id,
            visibility="public",
            center_lng=-73.9795,
            center_lat=40.7261,
            zoom=15.9,
            pitch=0,
            bearing=0,
            basemap_style="openfreemap-positron",
            show_basemap_labels=True,
        )
    elif current.get("visibility") != "public":
        raise RuntimeError("City in Shade has a non-public existing map; inspect it")
    return map_id


def build_client_sample(
    api: Api,
    path: str | None,
    title: str,
    checksum: str,
    kind: str,
    summary: str,
) -> str:
    """Import one pinned binary sample or reuse its single owned dataset."""
    matches = [d for d in api.list_own_datasets() if d["title"] == title]
    if len(matches) > 1:
        raise RuntimeError(f"ambiguous owned dataset title: {title}")
    if path:
        with open(path, "rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != checksum:
            raise RuntimeError(f"{title} artifact checksum differs from the pinned manifest")
    if matches:
        dataset_id = matches[0]["id"]
    else:
        if not path:
            raise RuntimeError(f"{title} needs its prepared artifact on first seed")
        dataset_id = api.ingest_binary(path, kind, title, summary)
    detail = api.get_dataset(dataset_id)
    expected_type = "pointcloud_dataset" if kind == "pointcloud" else "tiles3d_dataset"
    asset_key = "pointcloud" if kind == "pointcloud" else "tileset"
    asset = detail.get(asset_key) or {}
    # The archive seeded before its root geometric error was raised differs
    # only in tileset.json, and an instance that has it keeps it.
    expected_sizes = {81_123_042} if kind == "pointcloud" else {2_822_535, 2_822_533}
    if (
        detail.get("record_type") != expected_type
        or detail.get("visibility") != "public"
        or not asset.get("url")
        or asset.get("size_bytes") not in expected_sizes
    ):
        raise RuntimeError(f"{title} is not public or lacks its published {kind} asset")
    return dataset_id


def build_hurricanes(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """The line-story hero: every major Atlantic hurricane since 1950 from
    NOAA HURDAT2, drawn as per-6-hour segments so each track changes color and
    width as the storm intensifies and decays.

    Capabilities on display nothing else shows: render_mode 'arrow'
    (direction-of-motion arrows along the track), per-segment categorical
    line color, data-driven line width, line-center name labels.
    """
    name = HURRICANE_MAP
    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force)
    print("\n[hurricanes] Hurricane Alley (HURDAT2 majors since 1950)")
    by_title = api.datasets_by_title()

    def tracks_bytes() -> bytes:
        data, n_storms, n_segs = hurdat2_feed()
        print(f"  ({n_storms} major storms, {n_segs} track segments)")
        return data

    tracks_ds = _get_or_ingest(
        api,
        by_title,
        HURDAT2_TRACKS_TITLE,
        "atlantic_hurricanes.geojson",
        tracks_bytes,
        "Six-hourly best-track segments for every Atlantic hurricane since "
        "1950 that reached Category 3+: name, season, per-segment wind, "
        "pressure, Saffir-Simpson category and landfall flag. Source: NOAA "
        "NHC HURDAT2 (public domain).",
        force=force,
        timeout=600,
    )

    map_id = api.create_map(
        name,
        MAP_DESCRIPTIONS[name],
    )
    cat_colors = {
        "TD": "#9ca3af",
        "TS": "#60a5fa",
        "Cat 1": "#facc15",
        "Cat 2": "#fb923c",
        "Cat 3": "#f97316",
        "Cat 4": "#ef4444",
        "Cat 5": "#c026d3",
    }
    cat_match: list = ["match", ["get", "category"]]
    for k, v in cat_colors.items():
        cat_match += [k, v]
    cat_match.append("#9ca3af")
    # Direction-of-motion arrows go on a SEPARATE Cat 5-filtered layer: arrows
    # render per segment and cannot be zoom-gated, so arrow mode on all 9.5k
    # segments carpets the long extratropical legs in arrow soup at world
    # zoom (verified live 2026-07-04). Filtering to the rare Cat 5 legs keeps
    # them sparse and meaningful - the layer filter propagates to the arrow
    # companion.
    api.add_layer(
        map_id,
        {
            "dataset_id": tracks_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "Category 5 legs (arrows = motion)",
            "show_in_legend": False,
            "filter": ["==", ["get", "category"], "Cat 5"],
            "style_config": {
                "render_mode": "arrow",
                "builder": {
                    # White arrows read clearly against the magenta Cat-5
                    # line; dark purple is nearly invisible on it.
                    "arrow_color": "#ffffff",
                    "arrow_size": 16,
                    "arrow_spacing": 90,
                },
            },
            "paint": {
                "line-color": "#c026d3",
                "line-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    2,
                    2.8,
                    7,
                    6,
                ],
                "line-opacity": 0.9,
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            # No popup on the highlight layer: it overlaps the storm-tracks layer
            # on every Cat-5 segment, so enabling both made the feature popup pager
            # show each Cat-5 leg twice. The storm-tracks layer below owns popups.
            "popup_config": {"enabled": False},
        },
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": tracks_ds,
            "sort_order": 1,
            # Single source of dimming: layer opacity 1.0 × line-opacity 0.85 keeps
            # the intended ~0.85; 0.9 here would compound to a washed-out 0.765.
            "opacity": 1.0,
            "display_name": "Storm tracks (by intensity at each leg)",
            "style_config": {
                "mode": "categorical",
                "column": "category",
                # These colors are hand-picked (Saffir-Simpson), not a named ramp;
                # "custom" keeps the ramp picker honest instead of falsely showing
                # Dark2 selected. TD is included so the legend matches the paint
                # (which already colors TD via cat_colors) — degenerate/weak legs
                # are no longer an unlabeled gray on the map.
                "ramp": "custom",
                "categories": [
                    {"value": "TD", "color": "#9ca3af", "label": "Tropical depression"},
                    {"value": "TS", "color": "#60a5fa", "label": "Tropical storm"},
                    {"value": "Cat 1", "color": "#facc15", "label": "Category 1"},
                    {"value": "Cat 2", "color": "#fb923c", "label": "Category 2"},
                    {"value": "Cat 3", "color": "#f97316", "label": "Category 3"},
                    {"value": "Cat 4", "color": "#ef4444", "label": "Category 4"},
                    {"value": "Cat 5", "color": "#c026d3", "label": "Category 5"},
                ],
            },
            "paint": {
                "line-color": [
                    "case",
                    ["==", ["get", "category"], None],
                    "#9ca3af",
                    cat_match,
                ],
                "line-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    2,
                    [
                        "step",
                        ["to-number", ["get", "wind_kt"], 0],
                        0.7,
                        64,
                        1.1,
                        96,
                        1.8,
                        137,
                        2.8,
                    ],
                    7,
                    [
                        "step",
                        ["to-number", ["get", "wind_kt"], 0],
                        1.8,
                        64,
                        2.8,
                        96,
                        4.2,
                        137,
                        6,
                    ],
                ],
                "line-opacity": 0.85,
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            "label_config": {
                "column": "name",
                "fontSize": 11,
                # Raised from 4.2: at world/basin zoom, labelling every 6-hour
                # segment carpeted the map in repeated storm names. From ~z6 the
                # view is regional and names read instead of collide.
                "minZoom": 6,
                "placement": "line-center",
                "textColor": "#334155",
                "haloColor": "#ffffff",
                "haloWidth": 1.6,
                "allowOverlap": False,
            },
            "popup_config": {
                "enabled": True,
                "expression": "{name} ({season})",
                "visible_fields": [
                    "category",
                    "wind_kt",
                    "pressure_mb",
                    "status",
                    "landfall",
                ],
            },
        },
    )
    api.set_view(
        map_id,
        visibility="public",
        center_lng=-55,
        center_lat=28,
        zoom=2.8,
        pitch=0,
        bearing=0,
        basemap_style="openfreemap-positron",
        show_basemap_labels=True,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


# Exposure classes. Four colors, three breaks - step_expr's shape - over the
# number of DISTINCT major storms whose 100 km corridor reached a region.
# Chosen against the real distribution rather than by equal interval, measured
# on the 289 exposed regions the chain produces (2026-08-11): the counts run
# 1-23 and pile up in the middle (54 regions sit on exactly 7), so an equal
# interval over that range would flatten the whole Caribbean into one shade.
# These split it 87 / 83 / 113 / 6, and the top class IS the story - the six
# regions clearing 10 are the Gulf rim: Florida (23), Quintana Roo (16),
# Louisiana (15), Yucatan (13), Tamaulipas (11) and Texas (10).
EXPOSURE_BREAKS = [3, 6, 10]
EXPOSURE_COLORS = ["#fed976", "#feb24c", "#f03b20", "#800026"]


# The exposure chain's dataset titles, in DEPENDENCY order (each derives from
# the one before). --refresh-hurdat2 deletes them in reverse.
EXPOSURE_CHAIN_TITLES = (
    "Major Hurricane Corridors (100 km buffer)",
    "Coastal Regions Inside a Major Hurricane Corridor",
    "Hurricane Exposure by Coastal Region",
)
EXPOSURE_MAP = "Hurricane Exposure: Which Coasts the Major Storms Reach"
# The graded layer's display name, and the only stable handle on it. A refresh
# has to find the layer it is REPLACING, and it cannot do that by dataset id:
# the id it would look for comes from a title lookup, and a refresh that died
# after materializing but before swapping leaves a NEWER dataset under the same
# title, so the lookup returns an id the map has never referenced. Matching the
# name finds the layer whatever it currently points at.
EXPOSURE_LAYER_NAME = "Distinct major storms since 1950"
# Legend rows are about 190 px wide; the shorter the name, the less of it the
# legend cuts off.
# Light, so the outline of a small island does not swamp its fill.
EXPOSURE_OUTLINE_COLOR = "#e8b4a8"
EXPOSURE_LEGS_NAME = "Category 3+ storm tracks"
EXPOSURE_LEGS_PAINT = {
    "line-color": "#6b7a99",
    "line-opacity": 0.7,
}
BASIN_CONTEXT_NAME = "Regions no major storm reached"
BASIN_CONTEXT_PAINT = {
    "fill-pattern": "geolens-fill-hatch",
    "fill-color": "#64748b",
    "fill-opacity": 0.12,
    "fill-outline-color": "#cbd5e1",
}


def _build_exposure_chain(
    api: Api, by_title: dict, force: bool = False, force_analysis: bool = False
) -> dict:
    """Build (or reuse) the datasets behind the Hurricane Exposure map.

    Split out of the map builder because --refresh-hurdat2 needs exactly this
    and nothing else: the derived datasets CANNOT be refreshed in place -
    materialize always registers a NEW dataset - so a season update deletes
    them and runs this again, while the map itself survives. Two callers, one
    definition of the chain, so a parameter change cannot reach one and miss
    the other.

    `force_analysis` recomputes the three DERIVED datasets while leaving the
    two ingested inputs reused. --refresh-hurdat2 needs exactly that split: it
    has already swapped the tracks in place, so re-ingesting them would be
    wasted work, but it must build a replacement chain BESIDE the old one
    rather than deleting first. Titles collide during that window, which is
    fine - datasets_by_title keeps the newest match - and the old ids are
    captured by the caller before this runs.

    Returns the five dataset ids by role.
    """

    def major_legs_bytes() -> bytes:
        data, n_storms, n_legs = hurdat2_major_leg_feed()
        print(f"  ({n_storms} major storms, {n_legs} Category 3+ legs)")
        # The corridors buffered from these become the intersect OVERLAY, which
        # is capped at 1,000 features. ~260 storms today; the 422 would be
        # clear, but a heads-up beats reading it off a failed job.
        if n_storms > 1000:
            print(
                f"  ! WARNING: {n_storms} storms exceeds the 1,000-feature "
                "overlay cap; the intersect will be refused",
                file=sys.stderr,
            )
        return data

    legs_ds = _get_or_ingest(
        api,
        by_title,
        HURDAT2_LEGS_TITLE,
        "hurricane_major_legs.geojson",
        major_legs_bytes,
        HURDAT2_LEGS_SUMMARY,
        force=force,
        timeout=600,
    )

    def regions_bytes() -> bytes:
        data, n = coastal_regions_feed()
        print(f"  ({n} admin-1 regions in the Atlantic basin window)")
        return data

    regions_ds = _get_or_ingest(
        api,
        by_title,
        "Atlantic Basin Regions (Natural Earth admin-1)",
        "atlantic_basin_regions.geojson",
        regions_bytes,
        "States, provinces, parishes and island territories around the "
        "Atlantic hurricane basin - the Gulf of Mexico, the Caribbean, the "
        "eastern seaboard and the northern coast of South America. Source: "
        "Natural Earth admin-1, 1:10m (public domain).",
        force=force,
    )

    corridors_ds = _get_or_analyze(
        api,
        by_title,
        EXPOSURE_CHAIN_TITLES[0],
        legs_ds,
        "buffer",
        "The area within 100 km of a Category 3+ hurricane track, one corridor "
        "per storm. Computed in GeoLens with a geodesic buffer over the "
        "Category 3+ legs of the NOAA HURDAT2 best-track database.",
        force=force or force_analysis,
        distance_meters=EXPOSURE_BUFFER_METERS,
    )
    pieces_ds = _get_or_analyze(
        api,
        by_title,
        EXPOSURE_CHAIN_TITLES[1],
        regions_ds,
        "intersect",
        "One feature per region-and-storm pair: the part of an Atlantic basin "
        "region that fell inside a single major hurricane's 100 km corridor. "
        "Computed in GeoLens by intersecting the admin-1 regions with the "
        "buffered corridors.",
        force=force or force_analysis,
        mask_dataset_id=corridors_ds,
    )
    exposure_ds = _get_or_analyze(
        api,
        by_title,
        EXPOSURE_CHAIN_TITLES[2],
        pieces_ds,
        "dissolve",
        EXPOSURE_SUMMARY,
        force=force or force_analysis,
        by_field="region",
    )
    return {
        "legs": legs_ds,
        "regions": regions_ds,
        "corridors": corridors_ds,
        "pieces": pieces_ds,
        "exposure": exposure_ds,
    }


def _exposure_layer_body(exposure_ds: str) -> dict:
    """The graded exposure layer, as one reusable body.

    A function rather than a literal inside the builder because --refresh-hurdat2
    DELETES this layer (its dataset is replaced, not refreshed) and re-adds it.
    Re-adding through add_layer with the whole body, rather than PATCHing the
    existing layer, is deliberate: the layer-diff path has a known
    style-clobbering hazard, and a full POST cannot half-apply a style.
    """
    return {
        "dataset_id": exposure_ds,
        "sort_order": 0,
        "opacity": 1.0,
        "display_name": EXPOSURE_LAYER_NAME,
        "style_config": {
            "mode": "graduated",
            "column": "source_count",
            "ramp": "YlOrRd",
            "method": "manual",
            "breaks": EXPOSURE_BREAKS,
            "colors": EXPOSURE_COLORS,
            "colorLabel": "Distinct major storms",
        },
        "paint": {
            "fill-color": step_expr("source_count", EXPOSURE_BREAKS, EXPOSURE_COLORS),
            # Opaque enough to read as a choropleth, sheer enough that the
            # storm legs below still show through the darkest classes.
            "fill-opacity": 0.78,
            "fill-outline-color": EXPOSURE_OUTLINE_COLOR,
        },
        "popup_config": {
            "enabled": True,
            "expression": "{region}",
            "visible_fields": ["source_count"],
        },
    }


def build_hurricane_exposure(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """The analysis hero: the only showcase map that is a computed RESULT.

    Three real operations, each one a provenance-tracked derived dataset:

        Cat 3+ legs  --buffer 100 km-->  corridors
        coastal regions  --intersect corridors-->  exposed pieces
        exposed pieces  --dissolve by region-->  EXPOSURE

    The dissolve is what turns the pair rows into the map's number. Intersect
    emits exactly one row per (region, corridor) pair, and one corridor is one
    storm, so dissolve's generated `source_count` counts distinct major storms
    per region - while its union collapses that region's overlapping pieces
    into the single coastal footprint the fill is drawn on.

    Nothing here is styled by hand-computed data: open any of the three derived
    datasets and its provenance panel names the operation, the parameters and
    the layer it came from. That is the thing on display.
    """
    name = EXPOSURE_MAP
    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force)
    print("\n[hurricane-exposure] buffer -> intersect -> dissolve (HURDAT2 majors)")
    by_title = api.datasets_by_title()
    chain = _build_exposure_chain(api, by_title, force=force)
    legs_ds, exposure_ds = chain["legs"], chain["exposure"]

    map_id = api.create_map(
        name,
        "Which coastlines the Atlantic's major hurricanes actually reach, and "
        "how often. Built entirely inside GeoLens from the NOAA HURDAT2 best "
        "tracks: the Category 3+ legs of every storm since 1950 buffered by "
        "100 km, intersected with the region boundaries, then dissolved so "
        "each region carries the number of distinct major storms that came "
        "within that corridor. Darker means more storms. Open the exposure "
        "layer's dataset and its provenance panel replays the whole chain - "
        "buffer, intersect, dissolve - with the parameters each step ran on.",
    )
    # Exposure ON TOP (the viewer draws LOWER sort_order on top), the legs that
    # generated it underneath, so the map reads as cause and effect: this
    # storm track produced that coastal footprint.
    api.add_layer(map_id, _exposure_layer_body(exposure_ds))
    api.add_layer(
        map_id,
        {
            "dataset_id": legs_ds,
            "sort_order": 1,
            "opacity": 1.0,
            "display_name": EXPOSURE_LEGS_NAME,
            "visible": True,
            "paint": {
                **EXPOSURE_LEGS_PAINT,
                "line-width": ["interpolate", ["linear"], ["zoom"], 2, 0.8, 7, 2.6],
            },
            "layout": {"line-cap": "round", "line-join": "round"},
            "popup_config": {
                "enabled": True,
                "expression": "{name} ({season})",
                "visible_fields": ["peak_category", "peak_wind_kt", "major_legs"],
            },
        },
    )
    api.set_view(
        map_id,
        visibility="public",
        center_lng=-72,
        center_lat=25,
        zoom=3.2,
        pitch=0,
        bearing=0,
        basemap_style="openfreemap-positron",
        show_basemap_labels=True,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


def _seed_id(*parts: str) -> str:
    return str(uuid.uuid5(_SEED_NAMESPACE, "/".join(parts)))


def _story_scene(
    map_doc: dict,
    layer_visibility: dict[str, bool] | None = None,
    camera: dict | None = None,
    transition: str | None = None,
) -> dict:
    return {
        **({"transition": transition} if transition else {}),
        "map_id": map_doc["id"],
        "camera": camera
        or {
            "center": [map_doc["center_lng"], map_doc["center_lat"]],
            "zoom": map_doc["zoom"],
            "bearing": map_doc.get("bearing") or 0,
            "pitch": map_doc.get("pitch") or 0,
        },
        "layer_visibility": layer_visibility or {},
    }


def _story_chapter(
    key: str,
    title: str,
    scene: dict,
    text: str,
    extra_blocks: list[dict] | None = None,
) -> dict:
    return {
        "id": _seed_id("story", key),
        "title": title,
        "scene": scene,
        "blocks": [
            {
                "id": _seed_id("story", key, "text"),
                "type": "markdown",
                "v": 1,
                "config": {"text": text},
            },
            *(extra_blocks or []),
        ],
    }


def _story_block(key: str, name: str, kind: str, **fields) -> dict:
    return {"id": _seed_id("story", key, name), "type": kind, "v": 1, **fields}


def _story_blocks_chapter(
    key: str, title: str, scene: dict, blocks: list[dict]
) -> dict:
    """A chapter whose blocks are given whole, for text, images and buttons."""
    return {
        "id": _seed_id("story", key),
        "title": title,
        "scene": scene,
        "blocks": blocks,
    }


def _pinned_photos(
    api: Api, story_id: str, existing: bool, block_id: str, photos: list[dict]
) -> list[str]:
    """Asset ids of *photos* on the story, in the order given.

    The API doesn't list a story's assets or their file names, so the published
    block is the only record of what a previous run uploaded. A stored image is
    reused only when its alt text and caption are the pinned ones, wherever an
    editor has moved it; any photo without such an image is uploaded again.
    Every download is checked against its pinned SHA-256 before it is stored.
    """
    stored: list[dict] = []
    if existing:
        for chapter in api.story_document(story_id).get("chapters", []):
            for block in chapter.get("blocks", []):
                if block.get("id") != block_id:
                    continue
                if "asset_id" in block:
                    stored.append({**block["config"], "asset_id": block["asset_id"]})
                else:
                    stored.extend(block["config"].get("images", []))
    ids = []
    for photo in photos:
        found = next(
            (
                image["asset_id"]
                for image in stored
                if (image.get("alt"), image.get("caption"))
                == (photo["alt"], photo["caption"])
            ),
            None,
        )
        if found is None:
            data = fetch(photo["url"])
            if hashlib.sha256(data).hexdigest() != photo["sha256"]:
                raise RuntimeError(
                    f"{photo['filename']} differs from its pinned checksum"
                )
            found = api.upload_story_asset(story_id, photo["filename"], data)
        ids.append(found)
    return ids


def _upload_pinned_photo(api: Api, story_id: str, photo: dict) -> str:
    """Upload *photo* to the story after checking its pinned SHA-256."""
    data = fetch(photo["url"])
    if hashlib.sha256(data).hexdigest() != photo["sha256"]:
        raise RuntimeError(f"{photo['filename']} differs from its pinned checksum")
    return api.upload_story_asset(story_id, photo["filename"], data)


def seed_hurricane_story(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """The published story over the two hurricane maps, found by title.

    Updated in place on a rerun. Every figure in the text is read from the
    datasets behind the maps when this runs, so a refreshed HURDAT2 release
    changes the words with the data. The maps are not touched.
    """
    maps = api.list_maps()
    by_title = api.datasets_by_title()
    legs_ds = by_title.get(HURDAT2_LEGS_TITLE)
    exposure_ds = by_title.get(EXPOSURE_CHAIN_TITLES[2])
    if (
        HURRICANE_MAP not in maps
        or EXPOSURE_MAP not in maps
        or not (legs_ds and exposure_ds)
    ):
        raise RuntimeError(
            "the hurricane maps and their datasets are not seeded yet - run "
            "--only hurricanes and --only hurricane-exposure first"
        )
    print("\n[story] " + STORY_TITLE)
    tracks_map = api.get_map(maps[HURRICANE_MAP])
    exposure_map = api.get_map(maps[EXPOSURE_MAP])

    storms = api.aggregate(legs_ds, op="count")["count"]
    seasons = api.aggregate(legs_ds, op="stats", column="season", stats=["min", "max"])
    peaks = {
        row["value"]: row["count"]
        for row in api.aggregate(
            legs_ds, op="value_counts", column="peak_category", limit=10
        )["values"]
    }
    regions = api.aggregate(exposure_ds, op="count")["count"]
    top = api.aggregate(
        exposure_ds,
        op="group_by",
        group_column="region",
        stat="max",
        column="source_count",
        limit=3,
    )["groups"]

    by_peak = ", ".join(
        f"{peaks[c]} at {c.replace('Cat ', 'Category ')}"
        for c in sorted(peaks, reverse=True)
    )
    tracks_text = (
        f"From {seasons['min']} to {seasons['max']}, {storms} Atlantic storms "
        f"reached Category 3 or stronger in NOAA's HURDAT2 best tracks. Their "
        f"peak intensity: {by_peak}.\n\n"
        "Each track is drawn in six-hour segments. The color warms from blue "
        "tropical storm to magenta Category 5 as a storm intensifies, and the "
        "width follows wind speed.\n\n"
        f"Cover photo: {HURRICANE_PHOTO['caption']}"
    )
    ranked = ", ".join(f"{g['key']} ({g['value']})" for g in top)
    coasts_text = (
        "To see which coasts these storms reach, GeoLens buffered every "
        "Category 3+ leg by 100 km, intersected the corridors with Natural "
        "Earth regions and dissolved by region. The fill counts distinct "
        "major storms whose corridor touched a region; darker means more.\n\n"
        f"{regions} regions lie inside at least one corridor. The most "
        f"reached, with their storm counts: {ranked}.\n\n"
        "The corridor is a screening measure, not a damage or future-risk "
        "forecast."
    )
    legs_layer = next(
        (lay["id"] for lay in exposure_map["layers"] if lay["dataset_id"] == legs_ds),
        None,
    )
    if legs_layer is None:
        raise RuntimeError(
            f"{EXPOSURE_MAP!r} has no storm legs layer to show in the method chapter"
        )
    data_text = (
        "- **Tracks:** NOAA National Hurricane Center, HURDAT2 Atlantic "
        "best-track database (public domain).\n"
        "- **Regions:** Natural Earth.\n"
        "- **Method:** the Category 3+ storm legs, shown here, were buffered "
        "by 100 km, intersected with the regions and dissolved by region. Each "
        "derived dataset's provenance panel records the operation and its "
        "parameters.\n\n"
        "Both maps are open to explore: click a track or a region, and open "
        "any dataset's provenance."
    )
    summary = (
        "Every Atlantic storm since 1950 that reached Category 3, and the "
        "coasts that lie within 100 km of their tracks."
    )
    story_id = api.list_stories().get(STORY_TITLE)
    verb = "updated"
    if story_id is None:
        story_id = api.create_story(STORY_TITLE, summary)
        verb = "created"
    # The photo is the cover, shown once at the head of the story; a story that
    # already has a cover keeps it.
    photo_asset = (api.story_cover_asset(story_id) if verb == "updated" else None) or (
        _upload_pinned_photo(api, story_id, HURRICANE_PHOTO)
    )
    app_url = api.public_app_url()
    document = {
        "version": 1,
        "settings": {
            "navigation": True,
            "layout": "floating",
            "panel_position": "left",
            "transition": "glide",
        },
        "chapters": [
            _story_chapter(
                "tracks",
                "The tracks",
                _story_scene(tracks_map),
                tracks_text,
            ),
            _story_chapter(
                "coasts",
                "The coasts they reach",
                _story_scene(
                    exposure_map,
                    {legs_layer: False},
                    camera=HURRICANE_COASTS_CAMERA,
                ),
                coasts_text,
            ),
            _story_chapter(
                "data",
                "Where the data comes from",
                _story_scene(exposure_map, {legs_layer: True}),
                data_text,
                [
                    _story_block(
                        "data",
                        "tracks-map",
                        "button",
                        config={
                            "label": "Open the Hurricane Alley map",
                            "url": f"{app_url}/maps/{maps[HURRICANE_MAP]}",
                        },
                    ),
                    _story_block(
                        "data",
                        "exposure-map",
                        "button",
                        config={
                            "label": "Open the Hurricane Exposure map",
                            "url": f"{app_url}/maps/{maps[EXPOSURE_MAP]}",
                        },
                    ),
                ],
            ),
        ],
    }
    api.publish_story(
        story_id, STORY_TITLE, summary, document, cover_asset_id=photo_asset
    )
    print(f"  -> story {story_id} ({verb}, published, public)")
    return story_id


def _dashboard_map(
    api: Api, name: str, description: str, layer: dict
) -> tuple[str, dict, bool, str]:
    """Find or create the named map and its layer over ``layer["dataset_id"]``.

    Returns the map id, the map as found, whether it was created, and the
    layer id.
    """
    map_id = api.list_maps().get(name)
    created = map_id is None
    if created:
        map_id = api.create_map(name, description)
    current = api.get_map(map_id)
    found = next(
        (
            lay
            for lay in current["layers"]
            if lay["dataset_id"] == layer["dataset_id"]
        ),
        None,
    )
    if found is None:
        found = api.add_layer(map_id, layer)
    return map_id, current, created, found["id"]


# The widget type:version pairs the seeder reads back. A save that leaves this
# out is taken to read only the earlier kinds, so the server refuses to replace
# a stored newer widget.
DASHBOARD_READABLE = [
    "markdown:1",
    "indicator:1",
    "indicator:2",
    "bar_chart:1",
    "bar_chart:2",
    "histogram:1",
    "category_selector:1",
    "pie_chart:1",
    "feature_list:1",
    "table:1",
]


def _dashboard_widget(
    prefix: str,
    layer_id: str,
    key: str,
    kind: str,
    title: str,
    config: dict,
    v: int = 1,
) -> dict:
    """A data widget scoped to the map view, with an id stable across reruns.

    ``v`` is 2 for an indicator with a reference and for a bar chart that is
    not a plain category chart.
    """
    return {
        "id": _seed_id(prefix, key),
        "type": kind,
        "v": v,
        "title": title,
        "layer_id": layer_id,
        "scope": "view",
        "config": config,
    }


def seed_quake_dashboard(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """A public map whose dashboard summarizes the USGS earthquake layer.

    Its own map, found by name, so the pinned Restless Earth map stays as it
    is. The snapshot note lives in the map description.
    """
    quakes_ds = api.datasets_by_title().get(QUAKES_TITLE)
    if not quakes_ds:
        raise RuntimeError(
            f"{QUAKES_TITLE!r} is not seeded yet - run --only restless first"
        )
    print("\n[dashboard] " + DASHBOARD_MAP)
    edges = DASHBOARD_QUAKE_EDGES
    map_id, current, created, layer_id = _dashboard_map(
        api,
        DASHBOARD_MAP,
        DASHBOARD_MAP_DESCRIPTION,
        {
            "dataset_id": quakes_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "Earthquakes (last 30 days, by magnitude)",
            "paint": {
                "circle-radius": step_expr("mag", edges, [3, 5, 8, 12]),
                "circle-color": step_expr("mag", edges, DASHBOARD_QUAKE_COLORS),
                "circle-opacity": 0.85,
                "circle-stroke-color": "#7f1d1d",
                "circle-stroke-width": 0.5,
            },
            "style_config": DASHBOARD_QUAKE_STYLE,
            "popup_config": QUAKE_POPUP_CONFIG,
        },
    )

    def widget(key: str, kind: str, title: str, config: dict, v: int = 1) -> dict:
        return _dashboard_widget("dashboard", layer_id, key, kind, title, config, v)

    camera = (
        {
            **DASHBOARD_CAMERA,
            "pitch": 0,
            "bearing": 0,
            "basemap_style": "openfreemap-positron",
            "show_basemap_labels": True,
        }
        # Keyed on the stored view, so a rerun after a failed save still sets it.
        if current.get("center_lng") is None
        else {}
    )
    api.set_view(
        map_id,
        **camera,
        description=DASHBOARD_MAP_DESCRIPTION,
        visibility="public",
        dashboard_config={
            "version": 1,
            "readable": DASHBOARD_READABLE,
            "widgets": [
                widget("count", "indicator", "Earthquakes in view", {"stat": "count"}),
                widget(
                    "strongest",
                    "indicator",
                    "Strongest earthquake in view (magnitude)",
                    {
                        "stat": "max",
                        "column": "mag",
                        "reference": 6.0,
                        "reference_label": "Damaging-quake threshold",
                        "higher_is_better": False,
                        "comparison": "value",
                    },
                    v=2,
                ),
                widget(
                    "daily",
                    "bar_chart",
                    "Earthquakes per week",
                    {
                        "mode": "date",
                        "column": "event_time_utc_date_fmt",
                        "date_bucket": "week",
                        "stat": "count",
                        "limit": 8,
                    },
                    v=2,
                ),
                widget(
                    "magnitudes",
                    "histogram",
                    "Earthquakes by magnitude",
                    {"column": "mag", "bins": 20},
                ),
                widget(
                    "magtype",
                    "bar_chart",
                    "Reports by magnitude type",
                    {"column": "magtype", "stat": "count", "limit": 8},
                ),
                widget(
                    "network",
                    "category_selector",
                    "Reporting network",
                    {"column": "net"},
                ),
                widget(
                    "top",
                    "feature_list",
                    "Strongest earthquakes in view",
                    {
                        "title_column": "place",
                        "subtitle_column": "mag",
                        "sort_column": "mag",
                        "sort": "desc",
                        "page_size": 10,
                    },
                ),
            ],
        },
    )
    print(f"  -> map {map_id} ({'created' if created else 'updated'}, public)")
    return map_id


def seed_skyline_dashboard(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """A public map whose dashboard summarizes the Manhattan buildings layer.

    Its own map, found by name, so the Manhattan map stays as it is.
    """
    buildings_ds = api.datasets_by_title().get(SKYLINE_BUILDINGS_TITLE)
    if not buildings_ds:
        raise RuntimeError(
            f"{SKYLINE_BUILDINGS_TITLE!r} is not seeded yet - run "
            "--only manhattan first"
        )
    print("\n[skyline-dashboard] " + SKYLINE_DASHBOARD_MAP)
    layer = manhattan_buildings_layer(buildings_ds, 0)
    # The Map data table opens with the popup's fields, so it leads with the
    # building's name rather than survey columns.
    fields = ["title", "height_roof", "construction_year", "era"]
    layer["popup_config"] = {**layer["popup_config"], "visible_fields": fields}
    map_id, current, created, layer_id = _dashboard_map(
        api, SKYLINE_DASHBOARD_MAP, SKYLINE_DASHBOARD_DESCRIPTION, layer
    )
    existing = next((lay for lay in current["layers"] if lay["id"] == layer_id), None)
    current_popup = (existing or {}).get("popup_config") or {}
    if existing and current_popup.get("visible_fields") != fields:
        # Over the seed's popup, so a layer saved without one still sends `enabled`.
        popup = {**layer["popup_config"], **current_popup, "visible_fields": fields}
        api.update_layer(map_id, {"id": layer_id, "popup_config": popup})

    def widget(key: str, kind: str, title: str, config: dict, v: int = 1) -> dict:
        return _dashboard_widget(
            "skyline-dashboard", layer_id, key, kind, title, config, v
        )

    camera = SKYLINE_CAMERAS["dashboard"]
    api.set_view(
        map_id,
        center_lng=camera["center"][0],
        center_lat=camera["center"][1],
        zoom=camera["zoom"],
        pitch=camera["pitch"],
        bearing=camera["bearing"],
        basemap_style="openfreemap-dark",
        show_basemap_labels=False,
        description=SKYLINE_DASHBOARD_DESCRIPTION,
        visibility="public",
        dashboard_config={
            "version": 1,
            "panel": "bottom",
            "readable": DASHBOARD_READABLE,
            "widgets": [
                widget("count", "indicator", "Buildings in view", {"stat": "count"}),
                widget(
                    "tallest",
                    "indicator",
                    "Tallest roof in view (ft)",
                    {
                        "stat": "max",
                        "column": "height_roof",
                        "reference": 1239,
                        "reference_label": "Empire State roof",
                    },
                    v=2,
                ),
                widget(
                    "eras",
                    "pie_chart",
                    "Buildings by era",
                    {"column": "era", "stat": "count", "limit": 8},
                ),
                widget(
                    "era-table",
                    "table",
                    "Eras by tallest roof",
                    {
                        "group_column": "era",
                        "stats": [
                            {"stat": "count"},
                            {"stat": "max", "column": "height_roof"},
                        ],
                        "sort_by": 1,
                        "sort": "desc",
                    },
                ),
                {
                    "id": _seed_id("skyline-dashboard", "howto"),
                    "type": "markdown",
                    "v": 1,
                    "title": None,
                    "config": {
                        "text": "Move the map to change what the panel counts. "
                        "Click an era to filter the buildings.\n\n"
                        "Building footprints and heights: NYC Open Data."
                    },
                },
            ],
        },
    )
    print(f"  -> map {map_id} ({'created' if created else 'updated'}, public)")
    return map_id


def _skyline_tallest(
    api: Api, dataset_id: str, bbox: list[float], eras: list[str], limit: int = 2
) -> list[tuple[str, float]]:
    """The tallest roofs, in feet, of the given eras inside bbox, as (label, height).

    Ranked by row, because unnamed footprints share a "Built <year>" title.
    """
    rows = api.rows(
        dataset_id,
        {
            "op": "and",
            "args": [
                {"op": "in", "args": [{"property": "era"}, eras]},
                {
                    "op": "s_intersects",
                    "args": [{"property": "geometry"}, {"bbox": bbox}],
                },
            ],
        },
        sort="height_roof",
        limit=limit,
    )
    if len(rows) < limit:
        raise RuntimeError(f"fewer than {limit} buildings of {eras} inside {bbox}")
    return [
        (
            f"a tower completed in {row['title'].removeprefix('Built ')}"
            if row["title"].startswith("Built ")
            else row["title"],
            row["height_roof"],
        )
        for row in rows
    ]


def _skyline_count(
    api: Api, dataset_id: str, bbox: list[float], eras: list[str]
) -> int:
    return api.aggregate(
        dataset_id,
        op="count",
        bbox=bbox,
        filter={"op": "in", "args": [{"property": "era"}, eras]},
    )["count"]


def _the(label: str) -> str:
    """*label* as a noun phrase in running text: a building name takes "the"."""
    plain = label.lower().startswith(("a ", "an ", "the "))
    return label if plain else f"the {label}"


def seed_skyline_story(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """The published skyline story over the Manhattan map, found by title.

    Every chapter flies the one Manhattan map to its own camera. Updated in
    place on a rerun, and every figure in the text is read from the buildings
    dataset when this runs. The map is not touched.
    """
    maps = api.list_maps()
    by_title = api.datasets_by_title()
    buildings_ds = by_title.get(SKYLINE_BUILDINGS_TITLE)
    map_id = maps.get(SKYLINE_MAP)
    dashboard_id = maps.get(SKYLINE_DASHBOARD_MAP)
    stations_ds = by_title.get("NYC Subway Stations (MTA)")
    if not (buildings_ds and stations_ds and map_id and dashboard_id):
        raise RuntimeError(
            f"{SKYLINE_MAP!r} or {SKYLINE_DASHBOARD_MAP!r} is not seeded yet - "
            "run --only manhattan and --only skyline-dashboard first"
        )
    print("\n[skyline-story] " + SKYLINE_STORY_TITLE)
    app_url = api.public_app_url()
    manhattan = api.get_map(map_id)
    subway = [
        lay["id"] for lay in manhattan["layers"] if lay["dataset_id"] != buildings_ds
    ]

    total = api.aggregate(buildings_ds, op="count")["count"]
    by_era = {
        row["value"]: row["count"]
        for row in api.aggregate(
            buildings_ds, op="value_counts", column="era", limit=10
        )["values"]
    }
    tallest_all = api.aggregate(
        buildings_ds, op="stats", column="height_roof", stats=["max"]
    )["max"]
    pre_1930 = ["Pre-1900", "1900-1929"]
    downtown_n = _skyline_count(api, buildings_ds, SKYLINE_FIDI_BBOX, pre_1930)
    downtown_top = _skyline_tallest(
        api, buildings_ds, SKYLINE_FIDI_BBOX, pre_1930, limit=1
    )[0]
    midtown_n = _skyline_count(api, buildings_ds, SKYLINE_MIDTOWN_BBOX, ["1930-1949"])
    midtown_top = _skyline_tallest(
        api, buildings_ds, SKYLINE_MIDTOWN_BBOX, ["1930-1949"]
    )
    super_n = _skyline_count(api, buildings_ds, SKYLINE_57TH_BBOX, ["2015+"])
    super_top = _skyline_tallest(api, buildings_ds, SKYLINE_57TH_BBOX, ["2015+"])
    stations = api.aggregate(stations_ds, op="count")["count"]
    accessible = {
        str(row["value"]): row["count"]
        for row in api.aggregate(stations_ds, op="value_counts", column="ada", limit=5)[
            "values"
        ]
    }

    overview_text = (
        f"The map holds {total:,} building footprints in Lower and Midtown "
        "Manhattan. Each is raised to its surveyed roof height and colored by "
        "the decade it was built.\n\n"
        f"{by_era['1900-1929']:,} date from 1900 to 1929 and {by_era['Pre-1900']:,} "
        f"from before 1900. Only {by_era['2015+']:,} are from 2015 or later. The "
        f"tallest roof in the data is {tallest_all:,.0f} ft."
    )
    downtown_text = (
        f"The Financial District has {downtown_n:,} buildings from before 1930, "
        "packed into the narrow street grid at the island's tip.\n\n"
        f"The tallest of them is {_the(downtown_top[0])}, with a roof at "
        f"{downtown_top[1]:,.0f} ft."
    )
    midtown_text = (
        f"In Midtown, {midtown_n:,} buildings date from 1930 to 1949. The tallest "
        f"are {_the(midtown_top[0][0])} ({midtown_top[0][1]:,.0f} ft) and "
        f"{_the(midtown_top[1][0])} ({midtown_top[1][1]:,.0f} ft).\n\n"
        "Heights are surveyed roof heights, so antennas and spires are not "
        f"counted.\n\nPhotographs: {_LOC_CREDIT}. No known restrictions on "
        "publication."
    )
    # 111 West 57th Street (Steinway Tower, 2021) is recorded with the 1924
    # year of the Steinway Hall it rises from, so the era colors it as an old
    # building and the 2015+ ranking skips it.
    steinway = _skyline_tallest(
        api, buildings_ds, SKYLINE_57TH_BBOX, pre_1930, limit=1
    )[0]
    if steinway[0].endswith("1924") and super_top[1][1] < steinway[1] < super_top[0][1]:
        second = (
            f"The second tallest is 111 West 57th Street (Steinway Tower) at "
            f"{steinway[1]:,.0f} ft, completed in 2021. Its record keeps the "
            "1924 year of the Steinway Hall it rises from, so the map colors "
            "it as a 1920s building. After it comes "
        )
    else:
        second = "It is followed by "
    supertall_text = (
        f"Around 57th Street, {super_n:,} buildings went up in 2015 or later. "
        f"The tallest is {_the(super_top[0][0])}, with a roof at "
        f"{super_top[0][1]:,.0f} ft. {second}{_the(super_top[1][0])} at "
        f"{super_top[1][1]:,.0f} ft.\n\n"
        f"That is {super_top[0][1] - midtown_top[0][1]:,.0f} ft above "
        f"{_the(midtown_top[0][0])}, the tallest of the 1930s towers."
    )
    method_text = (
        "- **Buildings:** NYC Open Data building footprints, with roof height "
        "in feet and construction year. The era is derived from the year; "
        f"{by_era.get('Unknown', 0):,} footprints have none and show as "
        "Unknown.\n"
        f"- **Subway:** {stations} MTA stations, {accessible.get('1', 0)} of "
        "them fully ADA accessible, with the lines in official route "
        "colors.\n"
        "- **Method:** the figures in this story are counts and maxima "
        "computed from the dataset when it was written.\n\n"
        "The map and the dashboard behind this story are open to explore."
    )

    summary = (
        "Manhattan's buildings extruded to their roof heights and colored by "
        "construction era, from the Financial District to 57th Street."
    )
    story_id = api.list_stories().get(SKYLINE_STORY_TITLE)
    verb = "updated"
    if story_id is None:
        story_id = api.create_story(SKYLINE_STORY_TITLE, summary)
        verb = "created"

    gallery_id = _seed_id(
        "story", "skyline-midtown", "gallery", *(p["sha256"] for p in SKYLINE_PHOTOS)
    )
    asset_ids = _pinned_photos(
        api, story_id, verb == "updated", gallery_id, SKYLINE_PHOTOS
    )

    def scene(camera: str, show_subway: bool = False) -> dict:
        visibility = {layer_id: show_subway for layer_id in subway}
        return _story_scene(manhattan, visibility, SKYLINE_CAMERAS[camera])

    document = {
        "version": 1,
        "settings": {"navigation": True},
        "chapters": [
            _story_chapter(
                "skyline-overview",
                "Manhattan, building by building",
                scene("overview"),
                overview_text,
            ),
            _story_chapter(
                "skyline-downtown",
                "Downtown before 1930",
                scene("downtown"),
                downtown_text,
            ),
            _story_chapter(
                "skyline-midtown",
                "Midtown in the 1930s",
                scene("midtown"),
                midtown_text,
                [
                    {
                        "id": gallery_id,
                        "type": "gallery",
                        "v": 1,
                        "config": {
                            "images": [
                                {
                                    "asset_id": asset_id,
                                    "alt": photo["alt"],
                                    "caption": photo["caption"],
                                }
                                for asset_id, photo in zip(asset_ids, SKYLINE_PHOTOS)
                            ]
                        },
                    }
                ],
            ),
            _story_chapter(
                "skyline-supertalls",
                "57th Street since 2015",
                scene("supertalls"),
                supertall_text,
            ),
            _story_chapter(
                "skyline-method",
                "Where the data comes from",
                {**scene("method", show_subway=True), "transition": "cut"},
                method_text,
                [
                    {
                        "id": _seed_id("story", "skyline-method", "map"),
                        "type": "button",
                        "v": 1,
                        "config": {
                            "label": "Open the skyline map",
                            "url": f"{app_url}/maps/{map_id}",
                        },
                    },
                    {
                        "id": _seed_id("story", "skyline-method", "dashboard"),
                        "type": "button",
                        "v": 1,
                        "config": {
                            "label": "Open the skyline dashboard",
                            "url": f"{app_url}/maps/{dashboard_id}",
                        },
                    }
                ],
            ),
        ],
    }
    api.publish_story(
        story_id, SKYLINE_STORY_TITLE, summary, document, cover_asset_id=asset_ids[0]
    )
    print(f"  -> story {story_id} ({verb}, published, public)")
    return story_id


_ORBIT_LAYER = re.compile(r"^Sentinel-2 - (\d{4}-\d{2}-\d{2})")


def _map_layer(map_doc: dict, name: str) -> str:
    """The id of the one layer of *map_doc* called *name*."""
    return _map_layer_row(map_doc, name)["id"]


def _map_layer_row(map_doc: dict, name: str) -> dict:
    found = [lay for lay in map_doc["layers"] if lay.get("display_name") == name]
    if len(found) != 1:
        raise RuntimeError(
            f"{map_doc.get('name', 'a map')!r} has {len(found)} layers named "
            f"{name!r}, expected one"
        )
    return found[0]


def _orbit_passes(orbit: dict) -> dict[str, list[dict]]:
    """The orbit map's Sentinel-2 layers by acquisition date, newest date first."""
    passes: dict[str, list[dict]] = {}
    for layer in orbit["layers"]:
        match = _ORBIT_LAYER.match(layer.get("display_name") or "")
        if not match:
            continue
        try:
            date.fromisoformat(match.group(1))
        except ValueError:
            print(f"  skipping layer {layer['display_name']!r}: not a calendar date")
            continue
        passes.setdefault(match.group(1), []).append(layer)
    return dict(sorted(passes.items(), reverse=True))


def _earlier_pass(dates: list[str]) -> tuple[str, int]:
    """The older date nearest a week before the newest, and its gap in days."""
    newest = date.fromisoformat(dates[0])
    gaps = {d: (newest - date.fromisoformat(d)).days for d in dates[1:]}
    pick = min(gaps, key=lambda d: abs(gaps[d] - 7))
    return pick, gaps[pick]


def _tile_at(lng: float, lat: float, z: int) -> tuple[int, int]:
    n = 2**z
    x = int((lng + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def _tile_bbox(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """West, south, east, north of an XYZ tile."""
    n = 2**z

    def lat(row: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y)


def _has_pillow() -> bool:
    return importlib.util.find_spec("PIL") is not None


def _stitch_tiles(api: Api, dataset_id: str, z: int, x: int, y: int) -> bytes | None:
    """The tile's area as one 1024 px JPEG from the 4x4 tiles two zooms down.

    None when Pillow is missing or any of the sixteen tiles is empty.
    """
    if not _has_pillow():
        return None
    from PIL import Image

    canvas = Image.new("RGB", (1024, 1024))
    for row in range(4):
        for col in range(4):
            tile = api.raster_tile(dataset_id, z + 2, x * 4 + col, y * 4 + row)
            if not tile:
                return None
            with Image.open(io.BytesIO(tile)) as image:
                canvas.paste(image.convert("RGB"), (col * 256, row * 256))
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=85)
    return out.getvalue()


def _covers(b: list[float] | None, west, south, east, north) -> bool:
    return bool(b) and b[0] <= west and b[1] <= south and east <= b[2] and north <= b[3]


def _orbit_crop(
    api: Api,
    passes: dict[str, list[dict]],
    bounds: dict[str, list[float] | None],
    lng: float,
    lat: float,
) -> tuple[bytes, str]:
    """A true-colour tile of the point and the date of the scene it came from.

    The first zoom at which one scene covers the whole tile wins, so the crop
    has no empty corner, and the newest such scene is used. The 1024 px stitch
    asks for tiles two zooms deeper, so it stops at zoom 12.
    """
    for z in range(10, 15):
        x, y = _tile_at(lng, lat, z)
        box = _tile_bbox(z, x, y)
        for day, layers in passes.items():
            for layer in layers:
                if not _covers(bounds[layer["id"]], *box):
                    continue
                stitched = (
                    _stitch_tiles(api, layer["dataset_id"], z, x, y)
                    if z <= 12
                    else None
                )
                if stitched:
                    return stitched, day
                tile = api.raster_tile(layer["dataset_id"], z, x, y)
                if tile:
                    print("  image is a single 256 px tile (low resolution)")
                    return tile, day
    raise RuntimeError(
        f"no single Sentinel-2 scene covers the centre of {ORBIT_MAP!r}, so "
        "there is no image for the story"
    )


def _meets(b: list[float] | None, view: tuple[float, float, float, float]) -> bool:
    west, south, east, north = view
    return bool(b) and b[0] <= east and b[2] >= west and b[1] <= north and b[3] >= south


def _view_bbox(
    camera: dict, size: tuple[int, int] = (1280, 800)
) -> tuple[float, float, float, float]:
    """Roughly what a map of *size* pixels shows at the camera, as west, south, east, north."""
    lng, lat = camera["center"]
    degrees = 360 / (512 * 2 ** camera["zoom"])
    half_w = degrees * size[0] / 2
    half_h = degrees * size[1] / 2 * math.cos(math.radians(lat))
    return lng - half_w, lat - half_h, lng + half_w, lat + half_h


def _uncovered(
    rect: tuple[float, float, float, float], covers: list[list[float]]
) -> bool:
    """Whether any part of *rect* lies outside every rectangle in *covers*."""
    west, south, east, north = rect

    def cuts(low: int, high: int, lo: float, hi: float) -> list[float]:
        edges = {lo, hi}
        for c in covers:
            edges.update(min(max(c[i], lo), hi) for i in (low, high))
        return sorted(edges)

    xs = cuts(0, 2, west, east)
    ys = cuts(1, 3, south, north)
    return any(
        not any(
            c[0] <= (x0 + x1) / 2 <= c[2] and c[1] <= (y0 + y1) / 2 <= c[3]
            for c in covers
        )
        for x0, x1 in zip(xs, xs[1:])
        for y0, y1 in zip(ys, ys[1:])
    )


def _overlaps(rect: tuple[float, float, float, float], other: list[float]) -> bool:
    """Whether two rectangles share area, not just an edge."""
    return (
        rect[0] < other[2]
        and other[0] < rect[2]
        and rect[1] < other[3]
        and other[1] < rect[3]
    )


def _orbit_visibility(
    passes: dict[str, list[dict]],
    bounds: dict[str, list[float] | None],
    view: tuple[float, float, float, float],
    day: str,
) -> dict[str, bool]:
    """Layer visibility that fills the view with imagery, preferring *day*.

    Every scene of *day* that meets the view shows. A scene of another date
    shows only if its part of the view extends beyond all scenes of *day* and
    it either is older, so the map draws it below them, or does not overlap
    them. A newer scene that overlaps is dropped, which can leave a gap.
    """
    west, south, east, north = view
    preferred = [
        bounds[lay["id"]]
        for lay in passes.get(day, [])
        if _meets(bounds[lay["id"]], view)
    ]
    visibility = {}
    for other, layers in passes.items():
        for layer in layers:
            b = bounds[layer["id"]]
            if not _meets(b, view):
                visibility[layer["id"]] = False
            elif other == day:
                visibility[layer["id"]] = True
            else:
                part = (
                    max(b[0], west),
                    max(b[1], south),
                    min(b[2], east),
                    min(b[3], north),
                )
                draws_over = other > day and any(_overlaps(part, c) for c in preferred)
                visibility[layer["id"]] = not draws_over and _uncovered(part, preferred)
    return visibility


# The map beside a story panel on a 1440 x 900 window; a phone's is smaller.
_FRAMING_SIZE = (1100, 800)
_FRAMING_ZOOMS = (10.0, 10.5, 11.0, 11.5, 12.0)
_FRAMING_SHIFTS = sorted(
    ((dx, dy) for dx in (0, -0.05, 0.05, -0.1, 0.1, -0.2) for dy in (0, 0.05, -0.05)),
    key=lambda shift: math.hypot(*shift),
)
_FRAMING_PROBES = 60
# A phone's story map, and the point the orbit chapters are about: a
# candidate must keep Lower and Midtown Manhattan in the middle two-thirds of it.
_PHONE_FRAMING_SIZE = (390, 380)
_ORBIT_FOCUS = (-73.985, 40.74)


def _keeps_focus_on_phone(camera: dict) -> bool:
    """Whether Manhattan stays in the middle two-thirds of a phone-size map."""
    west, south, east, north = _view_bbox(camera, _PHONE_FRAMING_SIZE)
    lng, lat = _ORBIT_FOCUS
    return (
        west + (east - west) / 6 <= lng <= east - (east - west) / 6
        and south + (north - south) / 6 <= lat <= north - (north - south) / 6
    )


def _has_imagery(api: Api, layer: dict, lng: float, lat: float, cache: dict) -> bool:
    """Whether the scene draws a lit pixel at the point.

    A scene's bounds are its whole tile, but a satellite pass leaves empty
    corners inside it, which come back as black pixels.
    """
    z = 11
    n = 2**z
    fx = (lng + 180) / 360 * n
    fy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    x, y = int(fx), int(fy)
    key = (layer["dataset_id"], x, y)
    if key not in cache:
        cache[key] = api.raster_tile(layer["dataset_id"], z, x, y)
    tile = cache[key]
    if not tile:
        return False
    from PIL import Image, ImageStat

    with Image.open(io.BytesIO(tile)) as image:
        rgb = image.convert("RGB")
        # A 3 x 3 window, kept inside the tile, steadies a read at a JPEG edge.
        px = min(max(int((fx - x) * rgb.width), 1), rgb.width - 2)
        py = min(max(int((fy - y) * rgb.height), 1), rgb.height - 2)
        window = rgb.crop((px - 1, py - 1, px + 2, py + 2))
        return sum(ImageStat.Stat(window).mean) > 10


def _orbit_framing(
    api: Api,
    passes: dict[str, list[dict]],
    bounds: dict[str, list[float] | None],
    day: str,
    nominal: dict,
) -> tuple[dict, dict[str, bool]]:
    """The camera nearest *nominal* whose view is filled with imagery, and the
    layers that fill it.

    The first candidate, nearest and widest first, whose visible scenes cover the
    view and draw a lit pixel at a grid of points in it. When none does, the
    nominal camera, with whatever gap it leaves.
    """
    cache: dict = {}
    probes = 0
    named = passes.get(day, [])
    lng, lat = nominal["center"]
    zooms = sorted(
        {nominal["zoom"], *_FRAMING_ZOOMS}, key=lambda z: abs(z - nominal["zoom"])
    )
    for zoom in zooms:
        for dx, dy in _FRAMING_SHIFTS:
            center = [round(lng + dx, 4), round(lat + dy, 4)]
            camera = {**nominal, "center": center, "zoom": zoom}
            if not _keeps_focus_on_phone(camera):
                continue
            view = _view_bbox(camera, _FRAMING_SIZE)
            visibility = _orbit_visibility(passes, bounds, view, day)
            drawn = [
                lay
                for layers in passes.values()
                for lay in layers
                if visibility[lay["id"]]
            ]
            if not drawn or _uncovered(view, [bounds[lay["id"]] for lay in drawn]):
                continue
            # The chapter names this pass, so a view that hides it is no answer.
            if not any(visibility[lay["id"]] for lay in passes.get(day, [])):
                continue
            if not _has_pillow():
                return camera, visibility
            if probes == _FRAMING_PROBES:
                break
            probes += 1
            west, south, east, north = view
            points = [
                (west + (east - west) * fx, south + (north - south) * fy)
                for fx in (0.04, 0.35, 0.65, 0.96)
                for fy in (0.06, 0.5, 0.94)
            ]
            # Every point lit, and the named pass lighting at least one of them:
            # its bounds can meet the view through an empty swath corner alone.
            hits = [
                [
                    lay
                    for lay in drawn
                    if _meets(bounds[lay["id"]], (px, py, px, py))
                    and _has_imagery(api, lay, px, py, cache)
                ]
                for px, py in points
            ]
            if all(hits) and any(lay in hit for hit in hits for lay in named):
                return camera, visibility
    view = _view_bbox(nominal, _FRAMING_SIZE)
    print(f"  no camera near {nominal['center']} fills the view with the {day} pass")
    return nominal, _orbit_visibility(passes, bounds, view, day)


def _finite_number(value, what: str) -> float:
    """*value* as a finite number; an exact numeric string is accepted."""
    try:
        if value is None or isinstance(value, bool):
            raise ValueError
        number = float(Decimal(str(value).strip()))
    except (ValueError, InvalidOperation):
        number = math.nan
    if not math.isfinite(number):
        raise RuntimeError(f"the aggregate for {what} came back as {value!r}")
    return number


def _nyc_story_missing(api: Api) -> list[str]:
    """What the New York story reads that this instance does not have yet."""
    maps = api.list_maps()
    by_title = api.datasets_by_title()
    wanted = [
        *(
            (f"map {name!r}", name in maps)
            for name in (ORBIT_MAP, SKYLINE_MAP, CITY_SHADE_MAP, DASHBOARD_MAP)
        ),
        (f"dataset {SKYLINE_BUILDINGS_TITLE!r}", SKYLINE_BUILDINGS_TITLE in by_title),
        (
            "dataset 'NYC Subway Stations (MTA)'",
            "NYC Subway Stations (MTA)" in by_title,
        ),
        (f"dataset {CITY_SHADE_RESULT!r}", CITY_SHADE_RESULT in by_title),
        (f"story {STORY_TITLE!r}", STORY_TITLE in api.list_stories()),
    ]
    return [what for what, present in wanted if not present]


def seed_nyc_story_if_ready(
    api: Api, force: bool = False, force_pinned: bool = False
) -> str:
    """seed_nyc_story, or a "(missing: ...)" result when its inputs are absent.

    The default seed does not build City in Shade (``--showcase-121``) or the
    orbit map (``--no-sentinel2``), and a story that cannot be built must not
    fail the whole run.
    """
    missing = _nyc_story_missing(api)
    if missing:
        return "(missing: " + ", ".join(missing) + ")"
    return seed_nyc_story(api, force=force, force_pinned=force_pinned)


def seed_nyc_story(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """The published New York story across four showcase maps, found by title.

    Maps, layers and link targets are looked up by name when this runs. The
    cover is a tile the API renders from the newest Sentinel-2 scene on the orbit
    map, kept once the story has one. The orbit chapters' cameras are the ones
    near the orbit map's view that its scenes fill. The maps are not touched.
    """
    missing = _nyc_story_missing(api)
    if missing:
        raise RuntimeError(
            "the New York story is missing "
            + ", ".join(missing)
            + " - seed those first"
        )
    maps = api.list_maps()
    stories = api.list_stories()
    print("\n[nyc-story] " + NYC_STORY_TITLE)
    app_url = api.public_app_url()
    orbit = api.get_map(maps[ORBIT_MAP])
    manhattan = api.get_map(maps[SKYLINE_MAP])
    shade = api.get_map(maps[CITY_SHADE_MAP])
    if orbit.get("center_lng") is None or orbit.get("center_lat") is None:
        raise RuntimeError(f"{ORBIT_MAP!r} has no saved camera")

    passes = _orbit_passes(orbit)
    if len(passes) < 2:
        raise RuntimeError(f"{ORBIT_MAP!r} needs scenes from at least two dates")
    bounds = {
        lay["id"]: api.raster_bounds(lay["dataset_id"])
        for layers in passes.values()
        for lay in layers
    }
    orbit_camera = {
        "center": [orbit["center_lng"], orbit["center_lat"]],
        "zoom": 10.0,
        "bearing": 0,
        "pitch": 0,
    }
    # The cover is kept once the story has one, so a rerun makes no tile requests.
    story_id = stories.get(NYC_STORY_TITLE)
    cover = api.story_cover_asset(story_id) if story_id else None
    crop = None
    if cover is None:
        crop, _ = _orbit_crop(
            api, passes, bounds, orbit["center_lng"], orbit["center_lat"]
        )
    view = _view_bbox(orbit_camera)
    in_view = [
        day
        for day, layers in passes.items()
        if any(_meets(bounds[lay["id"]], view) for lay in layers)
    ]
    if not in_view:
        raise RuntimeError(f"no Sentinel-2 scene of {ORBIT_MAP!r} meets its view")
    newest = in_view[0]
    comparison = len(in_view) > 1
    if comparison:
        earlier, gap = _earlier_pass(in_view)
    else:
        print(
            f"  only the {newest} pass meets the view: "
            "no earlier-pass chapter without a change to show"
        )

    def orbit_scene(show: str, transition: str) -> dict:
        camera, shown = _orbit_framing(api, passes, bounds, show, orbit_camera)
        # A layer left out of the override would keep its saved visibility.
        visibility = {lay["id"]: False for lay in orbit["layers"]}
        visibility.update(shown)
        return _story_scene(orbit, visibility, camera, transition)

    buildings = _map_layer(manhattan, "Buildings (3D height, colored by era)")
    subway = _map_layer(manhattan, "Subway (official MTA colors)")
    stations = _map_layer(manhattan, "Stations (green = ADA accessible)")

    def manhattan_scene(camera: dict, transition: str, underground: bool) -> dict:
        visibility = {
            buildings: not underground,
            subway: underground,
            stations: underground,
        }
        return _story_scene(manhattan, visibility, camera, transition)

    shade_visibility = {
        _map_layer(shade, name): True
        for name in (
            "Canopy change in the study window",
            "Rectangular study window",
            "East Village source subset",
        )
    }

    # The datasets the scenes display, not the newest same-titled ones.
    buildings_ds = _map_layer_row(manhattan, "Buildings (3D height, colored by era)")[
        "dataset_id"
    ]
    stations_ds = _map_layer_row(manhattan, "Stations (green = ADA accessible)")[
        "dataset_id"
    ]
    canopy_ds = _map_layer_row(shade, "Canopy change in the study window")["dataset_id"]
    # Checked before the story or its cover exist, so a bad figure leaves nothing behind.
    total = int(
        _finite_number(api.aggregate(buildings_ds, op="count")["count"], "buildings")
    )
    tallest = _finite_number(
        api.aggregate(buildings_ds, op="stats", column="height_roof", stats=["max"])[
            "max"
        ],
        "the tallest roof",
    )
    station_count = int(
        _finite_number(api.aggregate(stations_ds, op="count")["count"], "stations")
    )
    classes = {
        row["value"]: int(_finite_number(row["count"], f"canopy class {row['value']}"))
        for row in api.aggregate(
            canopy_ds, op="value_counts", column="class", limit=10
        )["values"]
    }

    verb = "updated"
    if story_id is None:
        story_id = api.create_story(NYC_STORY_TITLE, NYC_STORY_SUMMARY)
        verb = "created"
    asset_id = cover or api.upload_story_asset(
        story_id, "new-york-from-orbit.jpg", crop
    )

    def text(key: str, body: str) -> dict:
        return _story_block(key, "text", "markdown", config={"text": body})

    def button(key: str, name: str, label: str, url: str) -> dict:
        return _story_block(key, name, "button", config={"label": label, "url": url})

    def separator(key: str) -> dict:
        return _story_block(key, "separator", "separator", config={"style": "line"})

    earlier_chapters = []
    if comparison:
        earlier_title = "A week earlier" if gap == 7 else "An earlier pass"
        earlier_chapters = [
            _story_blocks_chapter(
                "nyc-earlier",
                earlier_title,
                orbit_scene(earlier, "glide"),
                [
                    text(
                        "nyc-earlier",
                        f"The same place, now preferring the pass on {earlier}, "
                        f"{gap} days before the first. Each pass is its own "
                        "layer, so the scene swaps while the view stays near.\n\n"
                        "Coverage varies by tile: a corner of the view may come "
                        "from an older pass, and a newer pass that would overlap "
                        "this one is hidden, which can leave a gap. Cloud and "
                        "haze change from one date to the next.",
                    ),
                    separator("nyc-earlier"),
                ],
            ),
        ]
    document = {
        "version": 1,
        "settings": {"navigation": True},
        "chapters": [
            _story_blocks_chapter(
                "nyc-orbit",
                "From orbit",
                orbit_scene(newest, "fly"),
                [
                    text(
                        "nyc-orbit",
                        f"This is New York as the Sentinel-2 satellites saw it on "
                        f"{newest}. On the map, the satellite layers are true "
                        "color at 10 m a pixel and GeoLens draws them straight "
                        "from the public archive instead of keeping a copy. The "
                        "cover picture is different: a stored crop of one scene. "
                        "Contains modified Copernicus Sentinel data.\n\n"
                        "Each satellite pass covers the city in tiles, so where "
                        f"the {newest} scene stops, the map shows the nearest "
                        "other pass. Water is dark, the built-up city is gray "
                        "and the parks are green."
                        + (
                            ""
                            if comparison
                            else f"\n\nOnly the {newest} pass meets this view, "
                            "so there is no earlier pass to compare it with."
                        ),
                    ),
                ],
            ),
            *earlier_chapters,
            _story_blocks_chapter(
                "nyc-skyline",
                "The skyline",
                manhattan_scene(
                    {
                        "center": [-73.9806, 40.750],
                        "zoom": 15.0,
                        "bearing": -28,
                        "pitch": 60,
                    },
                    "fly",
                    False,
                ),
                [
                    text(
                        "nyc-skyline",
                        f"A second map holds {total:,} building footprints in "
                        "Lower and Midtown Manhattan. Height is the form of the "
                        "city: each footprint is raised to its surveyed roof "
                        f"height, up to {tallest:,.0f} ft.\n\n"
                        "Color is the construction era, from the oldest blocks "
                        "to the towers completed since 2015.",
                    )
                ],
            ),
            _story_blocks_chapter(
                "nyc-turn",
                "Turn the city",
                manhattan_scene(
                    {
                        "center": [-73.990, 40.744],
                        "zoom": 15.5,
                        "bearing": 120,
                        "pitch": 60,
                    },
                    "glide",
                    False,
                ),
                [
                    text(
                        "nyc-turn",
                        "The same map, turned to look at Lower Midtown from the "
                        "river side.\n\n"
                        "At this angle the older, lower blocks and the towers "
                        "beside them stand apart.",
                    )
                ],
            ),
            _story_blocks_chapter(
                "nyc-beneath",
                "What runs beneath",
                manhattan_scene(
                    {
                        "center": [-73.99, 40.735],
                        "zoom": 13.2,
                        "bearing": 0,
                        "pitch": 45,
                    },
                    "fly",
                    True,
                ),
                [
                    text(
                        "nyc-beneath",
                        "With the buildings switched off, the subway shows. The "
                        f"map draws {station_count:,} MTA stations and the lines "
                        "between them in their official route colors.",
                    ),
                    button(
                        "nyc-beneath",
                        "manhattan",
                        "Open the Manhattan map",
                        f"{app_url}/maps/{maps[SKYLINE_MAP]}",
                    ),
                ],
            ),
            _story_blocks_chapter(
                "nyc-trees",
                "Down to the trees",
                _story_scene(shade, shade_visibility, None, "fly"),
                [
                    text(
                        "nyc-trees",
                        "The last map is City in Shade: how tree canopy changed "
                        "between 2010 and 2017 around Tompkins Square Park. In "
                        f"the study window, {classes.get('Gain', 0):,} polygons "
                        f"mark canopy gained, {classes.get('Loss', 0):,} canopy "
                        f"lost and {classes.get('No Change', 0):,} no change.\n\n"
                        "The pale layer underneath is the larger source subset "
                        "the window was clipped from. It is a historical "
                        "sample, not a measure of today's shade.",
                    ),
                    button(
                        "nyc-trees",
                        "city-in-shade",
                        "Open the City in Shade map",
                        f"{app_url}/maps/{maps[CITY_SHADE_MAP]}",
                    ),
                    separator("nyc-trees"),
                    text(
                        "nyc-trees-next",
                        "That is the end of this tour. From here you can open "
                        "a dashboard of recent earthquakes or read the story "
                        "of the Atlantic's major hurricanes.",
                    ),
                    button(
                        "nyc-trees",
                        "dashboard",
                        "Open the earthquake dashboard",
                        f"{app_url}/maps/{maps[DASHBOARD_MAP]}",
                    ),
                    button(
                        "nyc-trees",
                        "hurricanes",
                        "Read the hurricane story",
                        f"{app_url}/stories/{stories[STORY_TITLE]}",
                    ),
                ],
            ),
        ],
    }
    api.publish_story(
        story_id, NYC_STORY_TITLE, NYC_STORY_SUMMARY, document, cover_asset_id=asset_id
    )
    print(f"  -> story {story_id} ({verb}, published, public)")
    return story_id


ATTRIBUTE_TITLES = {
    SKYLINE_BUILDINGS_TITLE: {
        "height_roof": "Roof height (ft)",
        "construction_year": "Year built",
        "era": "Era",
        "name": "Name",
        "title": "Building",
    },
    QUAKES_TITLE: {
        "place": "Place",
        "mag": "Magnitude",
        "event_time_utc_date_fmt": "Time (UTC)",
        "depth_num": "Depth (km)",
        "felt": "Felt reports",
        "tsunami": "Tsunami flag",
        "sig": "Significance",
        "magtype": "Magnitude type",
        "net": "Network",
    },
}


# Reader names for the USGS ComCat codes the earthquake dashboard counts. Only
# codes the USGS documentation names are listed. A label edit marks the field
# user-modified, so a service refresh does not clear it.
QUAKE_VALUE_LABELS = {
    "magtype": {
        "mb": "Body wave (mb)",
        "ml": "Local (ML)",
        "md": "Duration (Md)",
        "mww": "Moment, W-phase (Mww)",
        "mwr": "Moment, regional (Mwr)",
        "mwb": "Moment, body wave (Mwb)",
        "mw": "Moment (Mw)",
        "mb_lg": "Lg wave (mb_Lg)",
    },
    "net": {
        "us": "USGS NEIC",
        "ak": "Alaska Earthquake Center",
        "av": "Alaska Volcano Observatory",
        "pr": "Puerto Rico Seismic Network",
        "tx": "TexNet (Texas)",
        "nc": "Northern California (NCSN)",
        "ci": "Southern California (SCSN)",
        "hv": "Hawaiian Volcano Observatory",
        "uu": "University of Utah",
        "nn": "Nevada (UNR)",
        "uw": "Pacific Northwest (PNSN)",
        "ok": "Oklahoma Geological Survey",
        "nm": "New Madrid network (CERI)",
        "se": "Southeastern US network (CERI)",
    },
}
ATTRIBUTE_VALUE_LABELS = {QUAKES_TITLE: QUAKE_VALUE_LABELS}


def set_attribute_titles(api: Api) -> None:
    """Give the dashboard datasets readable column titles and code labels; a
    rerun changes nothing.

    Widgets and the Map data table label a column by its attribute title.
    """
    by_title = api.datasets_by_title()
    for dataset_title, titles in ATTRIBUTE_TITLES.items():
        dataset_id = by_title.get(dataset_title)
        if dataset_id is None:
            continue
        changed = 0
        for attr in api.attributes(dataset_id):
            title = titles.get(attr["field_name"])
            if title is None or attr["title"] == title:
                continue
            api.set_attribute_title(dataset_id, attr["id"], title)
            changed += 1
        print(f"  attribute titles: {dataset_title} ({changed} set)")
    for dataset_title, by_field in ATTRIBUTE_VALUE_LABELS.items():
        dataset_id = by_title.get(dataset_title)
        if dataset_id is None:
            continue
        changed = 0
        for attr in api.attributes(dataset_id):
            wanted = by_field.get(attr["field_name"])
            have = attr.get("value_labels") or {}
            if not wanted or all(have.get(k) == v for k, v in wanted.items()):
                continue
            api.set_attribute_value_labels(dataset_id, attr["id"], {**have, **wanted})
            changed += 1
        print(f"  value labels: {dataset_title} ({changed} set)")


def run_story_and_dashboard(api: Api) -> int:
    """Set attribute titles and value labels, then update dashboards and stories.

    Replace matching drafts and dashboard settings. Make both dashboard maps
    public and publish the stories. Skip the New York story if it lacks a
    required map, dataset or the hurricane story.
    """
    failed = False
    try:
        set_attribute_titles(api)
    except httpx.HTTPError as e:
        print(f"\nERROR in [set_attribute_titles]: {e}", file=sys.stderr)
        failed = True
    for seed in (
        seed_hurricane_story,
        seed_quake_dashboard,
        seed_skyline_dashboard,
        seed_skyline_story,
        seed_nyc_story_if_ready,
    ):
        try:
            result = seed(api)
            if result and result.startswith("(missing: "):
                print(_builder_outcome_line(seed.__name__, result))
        except (httpx.HTTPError, RuntimeError, TimeoutError) as e:
            print(f"\nERROR in [{seed.__name__}]: {e}", file=sys.stderr)
            if isinstance(e, httpx.HTTPStatusError):
                print(e.response.text[:500], file=sys.stderr)
            failed = True
    return 1 if failed else 0


def build_meteorites(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """The cluster hero: all ~32k located meteorite landings.

    Above 5,000 points the viewer switches from client GeoJSON clustering to
    SERVER-SIDE cluster tiles - this map exists to show that tier at full
    scale. Those tiles project the cols=-requested attribute
    columns onto unclustered features, so the Fell/Found colors, mass-graded
    radii and popups keep working past cluster max zoom (requires a backend
    at or after that fix). Count-graded cluster bubbles split apart on zoom
    into mass-graded circles colored Fell vs Found.
    """
    name = "Everything That Fell From the Sky"
    print("\n[meteorites] Everything That Fell From the Sky (server-side clusters)")
    by_title = api.datasets_by_title()

    def meteorites_bytes() -> bytes:
        data, n = meteorite_feed()
        print(f"  ({n} located meteorites)")
        return data

    met_title = "Meteorite Landings (Meteoritical Society)"
    # Heal instances seeded while the dataset was capped at 4,800 (the interim
    # workaround for attribute-less cluster tiles) BEFORE the map-exists skip,
    # so upgrades reach existing instances: swap the full feed in place,
    # keeping the dataset id / layer wiring.
    if not force and met_title in by_title:
        fc = api.dataset_feature_count(by_title[met_title])
        if fc and fc < 20000:
            print(
                f"  dataset has {fc} features (capped-era seed) - swapping in the full feed..."
            )
            api.reupload_geojson(
                by_title[met_title], "meteorite_landings.geojson", meteorites_bytes()
            )

    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force)

    met_ds = _get_or_ingest(
        api,
        by_title,
        met_title,
        "meteorite_landings.geojson",
        meteorites_bytes,
        "Every meteorite recovery: name, classification, "
        "mass, year, and whether it was seen falling ('Fell') or found "
        "later. Source: NASA Open Data / The Meteoritical Society (public "
        "domain).",
        force=force,
        timeout=900,
    )

    map_id = api.create_map(
        name,
        MAP_DESCRIPTIONS[name],
    )
    api.add_layer(
        map_id,
        {
            "dataset_id": met_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "Meteorites (amber = seen falling)",
            "paint": {
                "circle-radius": [
                    "step",
                    ["to-number", ["get", "mass_kg"], 0],
                    3,
                    1,
                    4.5,
                    10,
                    6,
                    100,
                    9,
                    1000,
                    13,
                ],
                "circle-color": [
                    "case",
                    ["==", ["get", "fall"], None],
                    "#94a3b8",
                    [
                        "match",
                        ["get", "fall"],
                        "Fell",
                        "#f59e0b",
                        "Found",
                        "#94a3b8",
                        "#94a3b8",
                    ],
                ],
                "circle-opacity": 0.9,
                "circle-stroke-color": "#1e293b",
                "circle-stroke-width": 0.7,
            },
            "style_config": {
                "mode": "categorical",
                "column": "fall",
                "ramp": "Dark2",
                "colorLabel": "Recovery",
                "sizeLabel": "Mass (kg)",
                "render_mode": "cluster",
                "categories": [
                    {"value": "Fell", "color": "#f59e0b", "label": "Seen falling"},
                    {"value": "Found", "color": "#94a3b8", "label": "Found later"},
                ],
                # >5000 features -> the viewer uses server-side cluster tiles
                # with these knobs (snake_case builder keys).
                "builder": {
                    "cluster_radius": 44,
                    "cluster_max_zoom": 8,
                    "cluster_color": "#6366f1",
                    "cluster_text_color": "#ffffff",
                    "cluster_text_size": 12,
                    "cluster_color_ramp": [
                        {"count": 25, "color": "#818cf8"},
                        {"count": 250, "color": "#6366f1"},
                        {"count": 2500, "color": "#4338ca"},
                    ],
                },
            },
            "popup_config": {
                "enabled": True,
                "expression": "{name}",
                "visible_fields": ["recclass", "mass_kg", "year", "fall"],
            },
        },
    )
    api.set_view(
        map_id,
        visibility="public",
        center_lng=12,
        center_lat=18,
        zoom=1.7,
        pitch=0,
        bearing=0,
        basemap_style="openfreemap-positron",
        show_basemap_labels=True,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


def ensure_matterhorn_overlays(
    api: Api,
    map_id: str,
    by_title: dict,
    routes_geojson: str | None = None,
    peaks_geojson: str | None = None,
) -> None:
    """Add only the missing OSM route and peak layers to an existing terrain map."""
    layer_names = {layer["display_name"] for layer in api.get_map(map_id)["layers"]}
    if {"Climbing routes (OSM)", "Route casing", "Peaks"} <= layer_names:
        return

    # Drape OSM climbing routes + named peaks on the terrain. Clip to the DEM
    # footprint so vectors sit on the mesh rather than plunging into the
    # out-of-coverage void (see fetch_osm_overlays).
    if routes_geojson or peaks_geojson:
        if not routes_geojson or not peaks_geojson:
            raise RuntimeError("both pinned Matterhorn overlay files are required")
        files = (
            (routes_geojson, MATTERHORN_ROUTES_SHA256),
            (peaks_geojson, MATTERHORN_PEAKS_SHA256),
        )
        overlays = []
        for filename, checksum in files:
            data = Path(filename).read_bytes()
            if hashlib.sha256(data).hexdigest() != checksum:
                raise RuntimeError(
                    "Matterhorn overlay artifact checksum differs from the pinned manifest"
                )
            overlays.append(json.loads(data))
        routes_fc, peaks_fc = overlays
    else:
        routes_fc, peaks_fc = fetch_osm_overlays((7.645, 45.961, 7.684, 45.988))
    if routes_fc["features"] and not (
        {"Climbing routes (OSM)", "Route casing"} <= layer_names
    ):
        # Dashed red route over a solid white casing - the classic alpine-map
        # convention. TWO layers on the SAME dataset (map-sync dedupes the tile
        # source); the viewer draws LOWER sort_order ON TOP, so the dashed
        # route takes 1 and the casing 2.
        routes_ds = _get_or_ingest(
            api,
            by_title,
            "Matterhorn Climbing Routes",
            "matterhorn_routes.geojson",
            lambda: json.dumps(routes_fc).encode(),
            "OSM alpine routes clipped to the swissALTI3D DEM footprint (incl. "
            "the Lion Ridge / cresta Leone Cervino). Source: OpenStreetMap "
            "contributors.",
            force=False,
        )
        if "Climbing routes (OSM)" not in layer_names:
            api.add_layer(
                map_id,
                {
                    "dataset_id": routes_ds,
                    "sort_order": 1,
                    "opacity": 1.0,
                    "display_name": "Climbing routes (OSM)",
                    "paint": {
                        "line-color": "#ff3b30",
                        "line-width": 3.0,
                        "line-dasharray": [2.4, 1.8],
                        "line-opacity": 1.0,
                    },
                    "layout": {"line-cap": "round", "line-join": "round"},
                    "popup_config": {
                        "enabled": True,
                        "expression": "{name}",
                        "visible_fields": ["sac_scale"],
                    },
                },
            )
        if "Route casing" not in layer_names:
            api.add_layer(
                map_id,
                {
                    "dataset_id": routes_ds,
                    "sort_order": 2,
                    "opacity": 1.0,
                    "display_name": "Route casing",
                    "show_in_legend": False,
                    "paint": {
                        "line-color": "#ffffff",
                        "line-width": 6.5,
                        "line-opacity": 0.95,
                    },
                    "layout": {"line-cap": "round", "line-join": "round"},
                },
            )
        print(f"  + {len(routes_fc['features'])} route segments (dashed, cased)")
    if peaks_fc["features"] and "Peaks" not in layer_names:
        peaks_ds = _get_or_ingest(
            api,
            by_title,
            "Matterhorn Peaks",
            "matterhorn_peaks.geojson",
            lambda: json.dumps(peaks_fc).encode(),
            "Named summits within the swissALTI3D DEM footprint. Source: "
            "OpenStreetMap.",
            force=False,
        )
        api.add_layer(
            map_id,
            {
                "dataset_id": peaks_ds,
                "sort_order": 3,
                "opacity": 1.0,
                "display_name": "Peaks",
                "paint": {
                    "circle-color": "#ffffff",
                    "circle-radius": 4,
                    "circle-stroke-color": "#0b0f14",
                    "circle-stroke-width": 1.5,
                },
                "label_config": {
                    "column": "label",
                    "fontSize": 12,
                    "textColor": "#0b0f14",
                    "haloColor": "#ffffff",
                    "haloWidth": 1.8,
                    "textAnchor": "bottom",
                    "textOffset": [0, -0.8],
                    "allowOverlap": False,
                },
                "popup_config": {
                    "enabled": True,
                    "expression": "{name}",
                    "visible_fields": ["ele"],
                },
            },
        )
        print(f"  + {len(peaks_fc['features'])} named peaks labeled")

    present = {layer["display_name"] for layer in api.get_map(map_id)["layers"]}
    if not {"Climbing routes (OSM)", "Route casing", "Peaks"} <= present:
        raise RuntimeError("Matterhorn route or peak overlays are unavailable")


def _swissalti_tile_ids(api: Api, by_title: dict) -> list[str]:
    """The swissALTI3D tile datasets, registered through a manifest on first seed.

    The tiles already present are complete only once the Swiss mosaic exists,
    since it is built after every manifest entry resolved; before that the
    manifest runs again, skipping the tiles it already imported.
    """
    ids = [ds for title, ds in sorted(by_title.items()) if title.startswith(SWISSALTI_TILE_PREFIX)]
    if ids and SWISSALTI_MOSAIC_TITLE in by_title:
        return ids
    print("  querying swissALTI3D STAC (regional AOI)...")
    tiles = fetch_swissalti_tiles()
    if not tiles:
        raise RuntimeError("no swissALTI3D 2m tiles matched the regional AOI")
    print(f"  registering {len(tiles)} COG tiles via manifest (downloads each)...")
    manifest = {
        "manifest_version": "1",
        "catalog": {"title": "Swiss Alps Terrain (Matterhorn)"},
        "datasets": [
            {
                "key": f"swissalti3d-{tag}",
                "title": f"{SWISSALTI_TILE_PREFIX}{tag} (Matterhorn)",
                "sources": [
                    {"type": "raster_cog", "uri": uri, "format": "geotiff"}
                ],
                "metadata": {
                    "crs": "EPSG:2056",
                    "organization": "swisstopo",
                    "license": "swisstopo OGD",
                    # swisstopo OGD requires the source credit on display.
                    # Recorded in the manifest provenance for now - see the
                    # ETOPO note above: nothing renders it over the tiles
                    # yet, so the credit still has to be met elsewhere.
                    "attribution": "© swisstopo",
                    "tags": ["dem", "swissalti3d", "matterhorn"],
                },
                "publication": {"intent": "ready"},
            }
            for tag, uri in sorted(tiles.items())
        ],
        "dry_run": False,
    }
    results = api.manifest_apply(manifest)
    # A failed entry is action="error" (no job_id). Abort before mosaicking
    # rather than silently building a VRT from a partial tile set; reuse
    # the dataset_id of already-ingested tiles (action="skip" on a re-run).
    errored = [r for r in results if r.get("action") == "error"]
    if errored:
        detail = "; ".join(
            f"{r.get('dataset_key')}: {r.get('message') or r.get('errors')}"
            for r in errored
        )
        raise RuntimeError(
            f"{len(errored)}/{len(results)} swissALTI3D manifest entries "
            f"failed: {detail}"
        )
    tile_ids = []
    for r in results:
        if r.get("job_id"):
            dataset_id = api.poll(r["job_id"])["dataset_id"]
        elif r.get("dataset_id"):
            dataset_id = r["dataset_id"]
        else:
            continue
        tag = r["dataset_key"].removeprefix("swissalti3d-")
        by_title[f"{SWISSALTI_TILE_PREFIX}{tag} (Matterhorn)"] = dataset_id
        tile_ids.append(dataset_id)
    if len(tile_ids) != len(tiles):
        raise RuntimeError(
            f"expected {len(tiles)} swissALTI3D tiles but only "
            f"{len(tile_ids)} resolved to datasets; aborting before VRT"
        )
    return tile_ids


def _copernicus_fill(api: Api, by_title: dict) -> str:
    """GLO-30 heights for the Swiss tiles' box, warped onto their grid.

    Mosaic members must share a CRS, data type and nodata value, so the fill
    is reprojected to EPSG:2056 as Float32 with the Swiss tiles' -9999 nodata.
    Only the blocks inside the box are read from the two 40 MB tiles.
    """
    if COPERNICUS_FILL_TITLE in by_title:
        return by_title[COPERNICUS_FILL_TITLE]
    print("  warping the Copernicus GLO-30 tile onto the Swiss grid...")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "copernicus-glo30-matterhorn.tif")
        try:
            subprocess.run(
                [
                    "gdalwarp", "-q",
                    "-t_srs", "EPSG:2056",
                    "-te", *COPERNICUS_FILL_BBOX, "-te_srs", "EPSG:4326",
                    "-tr", "20", "20", "-r", "bilinear",
                    "-ot", "Float32", "-dstnodata", "-9999",
                    "-of", "COG", "-co", "COMPRESS=DEFLATE",
                    *(f"/vsicurl/{url}" for url in COPERNICUS_DEM_TILES), path,
                ],
                check=True,
                env={**os.environ, **_GDAL_FETCH_ENV},
                timeout=900,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"gdalwarp could not build the Copernicus fill: {e}") from e
        dataset_id = api.ingest_binary(
            path, None, COPERNICUS_FILL_TITLE, SHOWCASE_METADATA[COPERNICUS_FILL_TITLE]["summary"]
        )
    by_title[COPERNICUS_FILL_TITLE] = dataset_id
    return dataset_id


def matterhorn_terrain(api: Api, by_title: dict) -> str:
    """The Matterhorn's terrain: the GLO-30 fill with the swissALTI3D tiles over it."""
    if MATTERHORN_TERRAIN_TITLE in by_title:
        dataset_id = by_title[MATTERHORN_TERRAIN_TITLE]
    else:
        # A mosaic draws later members over earlier ones, so the fill goes first.
        members = [_copernicus_fill(api, by_title), *_swissalti_tile_ids(api, by_title)]
        print(f"  mosaicking the fill and {len(members) - 1} Swiss tiles into a VRT...")
        job = api.vrt_create(
            members,
            MATTERHORN_TERRAIN_TITLE,
            SHOWCASE_METADATA[MATTERHORN_TERRAIN_TITLE]["summary"],
        )
        dataset_id = api.poll(job, timeout=600)["dataset_id"]
        by_title[MATTERHORN_TERRAIN_TITLE] = dataset_id
    api.patch_dataset(dataset_id, is_dem=True)
    return dataset_id


def move_matterhorn_to_full_terrain(api: Api, map_id: str, by_title: dict) -> None:
    """Move a map still drawn on the Swiss-only mosaic onto the filled terrain.

    Only a map whose terrain is still that mosaic is moved, so a hand-picked
    terrain is left alone. The relief layer is saved in place onto the new
    dataset, keeping its id, style and position, so story scenes that refer
    to it by id still find it.
    """
    swiss = by_title.get(SWISSALTI_MOSAIC_TITLE)
    current = api.get_map(map_id)
    terrain = current.get("terrain_config") or {}
    if swiss is None or terrain.get("source_dataset_id") != swiss:
        return
    moving = {layer["id"] for layer in current["layers"] if layer["dataset_id"] == swiss}
    referrers = _repoint_referrers(api, map_id, current, moving, {swiss})
    if referrers:
        print(
            f"  ! {current.get('name')}: {'; '.join(referrers)} would break; "
            "left on the Swiss-only terrain",
            file=sys.stderr,
        )
        return
    terrain_ds = matterhorn_terrain(api, by_title)
    body = []
    for layer in current["layers"]:
        item = {k: layer[k] for k in _LAYER_WRITABLE_FIELDS if layer.get(k) is not None}
        item["id"] = layer["id"]
        if layer["dataset_id"] == swiss:
            item["dataset_id"] = terrain_ds
            item["display_name"] = MATTERHORN_RELIEF_LAYER
        body.append(item)
    api.replace_map_layers(map_id, body, current.get("updated_at"))
    api.set_view(map_id, terrain_config={**terrain, "source_dataset_id": terrain_ds})
    print("  moved the terrain onto the Swiss and Copernicus mosaic")


def build_matterhorn(
    api: Api,
    force: bool = False,
    force_pinned: bool = False,
    routes_geojson: str | None = None,
    peaks_geojson: str | None = None,
) -> str:
    """The terrain hero: 3D mesh + hillshade + hypsometric tint from a VRT
    mosaic of swissALTI3D 2m lidar COGs, with dashed alpine climbing routes
    (white-cased, the classic Swiss-map convention) and labeled peaks."""
    name = "The Matterhorn in 3D"
    existing_id = api.list_maps().get(name)
    by_title = api.datasets_by_title()
    if _keep_existing_map(name, bool(existing_id), force, force_pinned):
        ensure_matterhorn_overlays(
            api, existing_id, by_title, routes_geojson, peaks_geojson
        )
        move_matterhorn_to_full_terrain(api, existing_id, by_title)
        return _announce_kept_map(name, force)
    print("\n[matterhorn] The Matterhorn (3D terrain via regional VRT mosaic)")
    vrt_title = SWISSALTI_MOSAIC_TITLE
    # The DEM mosaic and its 62 tile rasters are reused even under
    # --force: re-pushing them would re-download gigabytes for no change.
    # --force means "rebuild the MAP" here, like the vector builders rebuild
    # cheap datasets but nobody re-pulls ETOPO.
    if vrt_title in by_title:
        print("  [reuse] existing DEM mosaic")
        vrt_ds = by_title[vrt_title]
    else:
        tile_ids = _swissalti_tile_ids(api, by_title)
        print(f"  mosaicking {len(tile_ids)} tiles into a VRT...")
        vrt_job = api.vrt_create(
            tile_ids,
            vrt_title,
            "VRT mosaic of swissALTI3D 2m tiles around the Matterhorn. swisstopo OGD.",
        )
        vrt_ds = api.poll(vrt_job, timeout=600)["dataset_id"]
        by_title[vrt_title] = vrt_ds
    # A VRT does NOT inherit is_dem from its sources - set it or terrain won't
    # engage.
    api.patch_dataset(vrt_ds, is_dem=True)
    terrain_ds = matterhorn_terrain(api, by_title)
    map_id = api.create_map(name, MAP_DESCRIPTIONS[name])
    api.add_layer(
        map_id,
        {
            "dataset_id": terrain_ds,
            # Highest sort_order = BOTTOM of the stack (viewer draws lower
            # sort_order on top) - the relief sits under routes/casing/peaks.
            "sort_order": 4,
            "opacity": 1.0,
            "display_name": MATTERHORN_RELIEF_LAYER,
            "layer_type": "raster_geolens",
            "style_config": {"render_mode": "hillshade", "builder": {}},
            # illumination-anchor "map" keeps the NW (315 deg) lighting fixed
            # geographically instead of rotating with the bearing -150 camera.
            # _hypso-enabled adds the color-relief companion under the
            # hillshade (fixed 0-4000 m elevation ramp) - the "snowline hint".
            "paint": {
                "hillshade-illumination-direction": 315,
                "hillshade-illumination-anchor": "map",
                "hillshade-exaggeration": 0.75,
                "hillshade-shadow-color": "#16203a",
                "hillshade-highlight-color": "#ffffff",
                "hillshade-accent-color": "#3a4a63",
                "_hypso-enabled": True,
                "_hypso-ramp": "Viridis",
            },
        },
    )
    ensure_matterhorn_overlays(api, map_id, by_title, routes_geojson, peaks_geojson)
    # Exaggeration 1.0: the relief is dramatic enough honestly.
    api.set_view(
        map_id,
        visibility="public",
        terrain_config={
            "enabled": True,
            "source_dataset_id": terrain_ds,
            "exaggeration": 1.0,
        },
        **MATTERHORN_CAMERA,
        basemap_style="openfreemap-positron",
        show_basemap_labels=False,
    )
    warn_if_hidden_layers(api, map_id, name)
    print(f"  -> map {map_id}")
    return map_id


def _sentinel2_tile(f: dict) -> str:
    """The MGRS tile a Sentinel-2 STAC feature belongs to."""
    return f["properties"].get("grid:code") or (
        f["id"].split("_")[1] if "_" in f["id"] else f["id"]
    )


# Collection-1 ids read S2B_T18TXL_20260911T155930_L2A, legacy ids
# S2B_18TXL_20230911_0_L2A.
_SENTINEL2_SCENE_ID = re.compile(
    r"S2([A-D])_T?(\d{2}[C-X][A-Z]{2})_(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?"
)


# The MGRS tiles that cover the New York metro area the seeder imports, with
# where each lies within the group (W/X run west to east, K/L south to north).
_NEW_YORK_TILE_AREAS = {
    "18TWK": "south-west",
    "18TWL": "north-west",
    "18TXK": "south-east",
    "18TXL": "north-east",
}
_NEW_YORK_TILES = frozenset(_NEW_YORK_TILE_AREAS)


def _sentinel2_scene_fields(title: str) -> dict:
    """The scene's summary and Copernicus credit, from the item id in its title."""
    m = _SENTINEL2_SCENE_ID.match(title.removeprefix("Sentinel-2 TCI "))
    if not m:
        return {}
    unit, tile, year, month, day, hour, minute = m.groups()
    when = f"{year}-{month}-{day}" + (f" at {hour}:{minute} UTC" if hour else "")
    zone, north = int(tile[:2]), tile[2] >= "N"
    epsg = (32600 if north else 32700) + zone
    return {
        "summary": (
            f"Sentinel-2{unit} Level-2A true-color image (TCI) of MGRS tile "
            f"{tile}, acquired {when}. "
            + (
                "True-color satellite imagery of New York City and its "
                "surroundings. "
                if tile in _NEW_YORK_TILES
                else ""
            )
            + "Three 8-bit bands (red, green and blue "
            f"from B04, B03 and B02) at 10 m resolution in UTM zone {zone}"
            f"{'N' if north else 'S'} (EPSG:{epsg}), on the tile's 10,980 x "
            "10,980 pixel grid. Registered from Element84 Earth Search, the STAC "
            "catalog of Sentinel-2 L2A Cloud-Optimized GeoTIFFs on AWS Open Data."
        ),
        "attribution": f"Contains modified Copernicus Sentinel data {year}",
    }


def _scene_layer_area(tile: str) -> str:
    """Where a tile lies for a legend reader; a tile outside New York keeps its code."""
    return _NEW_YORK_TILE_AREAS.get(tile, f"T{tile}")


def _sentinel2_layer_label(item: dict) -> str:
    """A scene layer's name. Tiles imaged on one pass share a date; where each
    lies tells their layers apart."""
    day = item["datetime_start"][:10]
    m = _SENTINEL2_SCENE_ID.match(item["id"])
    return f"{day} ({_scene_layer_area(m.group(2))})" if m else day


_TILE_CODE_LAYER = re.compile(
    r"^Sentinel-2 - (\d{4}-\d{2}-\d{2}) \(T(\d{2}[C-X][A-Z]{2})\)$"
)


def _renamed_scene_layer(display_name: str | None) -> str | None:
    """The name a scene layer named by its tile code takes, or None."""
    m = _TILE_CODE_LAYER.match(display_name or "")
    if not m or m.group(2) not in _NEW_YORK_TILE_AREAS:
        return None
    return f"Sentinel-2 - {m.group(1)} ({_NEW_YORK_TILE_AREAS[m.group(2)]})"


def _sentinel2_item(f: dict) -> dict:
    """One build_sentinel2 import item from a Sentinel-2 STAC feature."""
    # Collection-1 items use projection-extension v2 "proj:code"
    # ("EPSG:32618"); legacy items carry integer "proj:epsg".
    epsg = f["properties"].get("proj:epsg")
    if epsg is None:
        code = f["properties"].get("proj:code") or ""
        epsg = int(code.split(":")[1]) if code.upper().startswith("EPSG:") else None
    dt = f["properties"].get("datetime", "")
    return {
        "id": f["id"],
        "collection": f.get("collection", "sentinel-2-l2a"),
        "title": f"Sentinel-2 TCI {f['id']}",
        "data_asset_href": (f.get("assets") or {}).get("visual", {}).get("href"),
        # The item's rel=self link. The backend records it
        # as origin_ref.item_href, which is what makes the dataset
        # REFRESHABLE - without it every refresh 409s origin_unavailable.
        # The in-app import flow captures this server-side via the
        # search proxy; this direct-import path must supply it itself.
        # None-tolerant: a catalog that publishes no self link still
        # imports, it just cannot refresh (and the seed-end refresh
        # pass reports exactly that).
        "item_href": next(
            (
                link.get("href")
                for link in f.get("links", [])
                if link.get("rel") == "self"
            ),
            None,
        ),
        "bbox": f.get("bbox"),
        "epsg": epsg,
        "datetime_start": dt,
        "datetime_end": dt,
        "keywords": ["sentinel-2", "true-color", "imagery", "esa", "copernicus"],
    }


def _sentinel2_pinned_item() -> dict:
    """The T18TWL item PINNED_HARBOR_SCENE_ID names, fetched by id.

    geolens-examples' sentinelNYHarbor fixture names this scene, so a search
    that could not find it must fail loudly rather than let T18TWL fall back
    to its newest scene in silence.
    """
    for collection in ("sentinel-2-c1-l2a", "sentinel-2-l2a"):
        body = {"collections": [collection], "ids": [PINNED_HARBOR_SCENE_ID]}
        r = httpx.post(f"{SENTINEL_STAC}/search", json=body, timeout=60.0)
        r.raise_for_status()
        found = r.json().get("features", [])
        if found and (found[0].get("assets") or {}).get("visual", {}).get("href"):
            return found[0]
    raise RuntimeError(
        f"pinned Sentinel-2 scene {PINNED_HARBOR_SCENE_ID!r} (tile T18TWL) was "
        "not found with a usable visual asset in sentinel-2-c1-l2a or "
        "sentinel-2-l2a; geolens-examples' sentinelNYHarbor fixture names it "
        "by id, so falling back to the newest tile would silently break it"
    )


def _sentinel2_items() -> list[dict]:
    """Newest low-cloud Sentinel-2 TCI item per MGRS tile, T18TWL pinned.

    Query the STAC API DIRECTLY (the backend /services/stac/search proxy 502s
    on the SSRF IP-pin against Element84's CloudFront edge). Collection-1
    (sentinel-2-c1-l2a) supersedes the legacy sentinel-2-l2a collection and
    is where NEW acquisitions land - fall back to legacy only if c1 returns
    nothing for the AOI.
    """
    feats: list = []
    for collection in ("sentinel-2-c1-l2a", "sentinel-2-l2a"):
        body = {
            "collections": [collection],
            "bbox": SENTINEL_BBOX,
            "query": {"eo:cloud_cover": {"lt": 10}},
            "sortby": [{"field": "properties.datetime", "direction": "desc"}],
            "limit": 24,
        }
        r = httpx.post(f"{SENTINEL_STAC}/search", json=body, timeout=60.0)
        r.raise_for_status()
        feats = r.json().get("features", [])
        if feats:
            break
    if feats:
        newest = feats[0]["properties"].get("datetime", "?")[:10]
        print(f"  newest low-cloud scene: {newest} ({collection})")
    if not any((f.get("assets") or {}).get("visual", {}).get("href") for f in feats):
        # A pin resolving T18TWL is not evidence the AOI search itself is
        # healthy: a wider outage here would otherwise leave every OTHER
        # tile silently missing, and --force would rebind the map to one.
        raise RuntimeError("no low-cloud Sentinel-2 TCI items matched the NYC AOI")

    pinned_feat = _sentinel2_pinned_item()
    items = [_sentinel2_item(pinned_feat)]
    seen_tiles = {_sentinel2_tile(pinned_feat)}
    for f in feats:
        a = (f.get("assets") or {}).get("visual")  # TCI COG
        if not a or not a.get("href"):
            continue
        # One scene per MGRS tile, newest first - a per-DATE dedupe stacked
        # revisits of the SAME tile and left neighboring tiles uncovered, so
        # half the metro showed basemap instead of imagery.
        tile = _sentinel2_tile(f)
        if tile in seen_tiles:
            continue
        seen_tiles.add(tile)
        items.append(_sentinel2_item(f))
        if len(items) >= 6:
            break
    return items


def _shared_only_by(response: "httpx.Response", map_ids: set) -> bool:
    """Whether *response* refuses a delete only for maps in *map_ids*."""
    if response.status_code != 422:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict) or body.get("code") != "dataset_in_shared_maps":
        return False
    held_by = {m.get("id") for m in body.get("shared_maps") or []}
    return bool(held_by) and held_by <= map_ids


def _pending_map_name(name: str) -> str:
    """The private map that holds a force rebuild's scenes until they are deleted."""
    return f"{name} - scenes pending delete"


def _stale_sentinel_targets(
    api: Api, name: str
) -> tuple[list[str], list[str], dict[str, str]]:
    """This account's rows under *name*, its pending-delete maps, and the
    seeder's scenes either of them shows, by id with their titles."""
    own_maps = [
        m for m in api.list_all_maps() if m.get("created_by_username") == api.username
    ]
    stale_maps = [m["id"] for m in own_maps if m.get("name") == name]
    pending_maps = [
        m["id"] for m in own_maps if m.get("name") == _pending_map_name(name)
    ]
    own_titles = {d["id"]: d["title"] for d in api.list_own_datasets()}
    doomed: dict[str, str] = {}
    for map_id in stale_maps + pending_maps:
        for layer in api.get_map(map_id).get("layers", []):
            ds_id = layer.get("dataset_id")
            title = own_titles.get(ds_id, "")
            if layer.get("layer_type") == "raster_geolens" and title.startswith(
                "Sentinel-2 TCI "
            ):
                doomed[ds_id] = title
    return stale_maps, pending_maps, doomed


def _clear_stale_sentinel(
    api: Api,
    name: str,
    doomed: dict[str, str],
    stale_maps: list[str],
    pending_maps: list[str],
    force: bool,
    force_pinned: bool,
) -> list[str]:
    """Delete the doomed scenes and the stale rows under *name*; return the rows kept.

    The scenes are tried first, so a dependent-VRT 409 aborts with every stale
    map standing. A scene one of those maps shares is refused with 422
    dataset_in_shared_maps instead, and the server asks that only after its
    VRT check, so the 422 also proves no VRT holds the scene.

    Those held scenes go onto a private map named by _pending_map_name, which
    blocks no delete, before the stale rows let go of them: a deleted row
    takes its layers with it, and a kept (pinned) row has just their layers
    removed, since narrowing it would revoke the share links the examples
    use. The scenes are deleted next and the private map last. A run stopped
    anywhere in between leaves every scene on a map the next run reads.
    """
    stale = set(stale_maps)
    held: dict[str, str] = {}
    for ds_id, title in doomed.items():
        try:
            api.delete_dataset(ds_id, title)
        except httpx.HTTPStatusError as e:
            if _shared_only_by(e.response, stale):
                held[ds_id] = title
                continue
            blockers = ""
            if e.response.status_code == 409:
                try:
                    det = e.response.json().get("detail")
                    if isinstance(det, dict) and det.get("dependent_vrts"):
                        blockers = f" (dependent VRTs: {det['dependent_vrts']})"
                except ValueError:
                    pass
            raise RuntimeError(
                f"force recreate aborted: scene {title!r} could not be "
                f"deleted{blockers}; the stale showcase maps were NOT "
                f"deleted - resolve the dependency and rerun"
            ) from e
    if held:
        pending = (
            pending_maps[0]
            if pending_maps
            else api.create_map(
                _pending_map_name(name),
                "Scenes a --force rebuild of the Sentinel-2 map is deleting.",
            )
        )
        pending_maps = [pending, *pending_maps[1:]]
        already = {
            layer.get("dataset_id")
            for layer in api.get_map(pending).get("layers", [])
        }
        for ds_id in held:
            if ds_id not in already:
                api.add_layer(
                    pending, {"dataset_id": ds_id, "layer_type": "raster_geolens"}
                )
    retained: list[str] = []
    for map_id in stale_maps:
        # This delete destroys the uuid the examples gallery links, so the
        # pin is asked per row here; it is why the --force-pinned help singles
        # this map out.
        if _keep_existing_map(name, True, force, force_pinned):
            retained.append(map_id)
            for layer in api.get_map(map_id).get("layers", []):
                if layer.get("dataset_id") in held:
                    api.delete_layer(map_id, layer["id"])
            print(f"  [pinned] keeping map {map_id} - rebound in place below")
            continue
        api.delete_map(map_id)
        print(f"  [force] deleted existing map {map_id}")
    for ds_id, title in held.items():
        api.delete_dataset(ds_id, title)
    for map_id in pending_maps:
        api.delete_map(map_id)
    if doomed:
        print(f"  [force] deleted {len(doomed)} attached scene datasets")
    return retained


def build_sentinel2(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """The by-reference hero: recent low-cloud Sentinel-2 true color over NYC,
    streamed straight from the AWS open-data COGs - zero download at seed
    time; Titiler needs S3 egress at VIEW time.

    Alone among the builders this one does NOT return early on a pinned keep.
    `--only sentinel2 --force` is the documented repair for an instance seeded
    before item_href was sent, and this map is pinned, so an early return would
    leave that repair reachable only through --force-pinned - the one flag that
    mints the new uuid the examples must not get. Instead the pin is honoured
    by REUSING the row: the force preflight, the scene deletion and the STAC
    import all run exactly as they do without a pin, and only create_map is
    skipped, in favour of rebinding the existing map's layers in place."""
    name = "New York From Orbit: Sentinel-2 by Reference"
    keep_pinned_row = _keep_existing_map(
        name, _map_exists(api, name), force, force_pinned
    )
    if keep_pinned_row and not force:
        # The ordinary already-built skip; nothing to repair.
        return _announce_kept_map(name, force)
    if keep_pinned_row:
        print(
            f"  [pinned] {name} will be REPAIRED in place: its scenes are "
            "re-imported and its layers rebound, and the map keeps its id and "
            "share links (--force-pinned would DELETE this row and its share "
            "links first, then rebuild - this map is the one pinned map where "
            "the override destroys the id rather than leaving it behind)"
        )
    print("\n[sentinel2] New York From Orbit (COGs by reference)")
    items = _sentinel2_items()
    # href -> own dataset id for holdings the force preflight proved the
    # skip-fallback can use; consulted before the by-title fallback because
    # titles are NOT unique (see datasets_by_title) and the newest same-titled
    # row is not necessarily the row holding the asset.
    resolved_by_href: dict[str, str] = {}
    # Same-named rows the loop below kept instead of deleting. Every one of
    # them loses its layers to the scene cascade, so every one is rebound.
    retained_rows: list[str] = []
    if force:
        # The shared-scene and conflict scans
        # below must see EVERY map and dataset. --username can select a
        # non-admin account, and non-admin listings are visibility-filtered -
        # a stranger's PRIVATE map layering one of these public scenes would
        # be invisible to the sweep and its imagery silently
        # cascaded away by the delete.
        if "admin" not in api.roles:
            raise RuntimeError(
                "force recreate requires an admin account: a non-admin "
                "listing cannot see other users' private maps, so the "
                "shared-scene protection would be blind"
            )
        # --force must REBUILD, not duplicate - the import
        # endpoint dedupes on source_url and returns status="skipped" WITHOUT
        # updating origin_ref, so a rerun over existing scenes could never
        # record fresh bindings. Deleting the SCENES first is what makes
        # `--only sentinel2 --force` the supported repair for instances seeded
        # before item_href was sent.
        #
        # The map ROW is a separate question from the
        # scenes, and since the name is pinned the two now part company. The
        # scene deletion and re-import below are what the repair actually is,
        # and they run unchanged; the map row is kept and rebound in place
        # (see _replace_map_layers at the end of this function), so the uuid
        # and share token geolens-examples links survive the repair. Only
        # --force-pinned goes back to deleting the row. The kept row loses
        # the scene layers along with the scenes, so it is left layer-less in
        # between rather than dangling.
        #
        # Three deliberate shapes here:
        #
        # * Runs AFTER the catalog search succeeded: a flaky
        #   Element84 must fail this builder BEFORE it destroys a working
        #   showcase, not after.
        # * Enumerates ALL owned maps under the name via list_all_maps():
        #   list_maps() collapses a name to the newest id, and the
        #   old --force behavior could stack duplicates; deleting only the
        #   newest would cascade the survivors' layers away and leave husks.
        # * Deletes only scene datasets ATTACHED to those maps, intersected
        #   with own+prefix+raster: a bare title-prefix sweep would
        #   destroy an operator's unrelated same-prefixed import, and a bare
        #   attached-layer sweep would destroy a shared context dataset if a
        #   styling pass ever adds one to this map.
        # * Aborts BEFORE deleting when a selected asset is held by a dataset
        #   the rebuild can neither delete nor resolve: the
        #   import dedupe is instance-wide on asset href, and the
        #   skip-fallback below resolves own datasets by seeder title only.
        #   A holding survives the rebuild unless it is in the deletion set,
        #   and satisfies the fallback only if it is own-owned AND still
        #   carries the seeder title - anything else (a foreign import, an
        #   ownerless row, an own manual import or renamed scene) would
        #   dedupe-skip into a missing scene or an all-conflict raise after
        #   the maps were already gone. Keyed the same way the backend guard
        #   is: origin_ref.asset_href, source_url as fallback.
        # * Tries the datasets BEFORE the maps: a scene serving a
        #   committed VRT or an in-progress generation makes its DELETE 409
        #   DependentVrtError, and that check is server-side only (origin_ref
        #   and derived_from expose no VRT sources client-side) - the delete
        #   itself is the only authoritative probe. Failing on it aborts with
        #   every stale map still standing, instead of discovering the block
        #   after the showcase is gone. See _clear_stale_sentinel for the
        #   scenes the stale maps themselves hold.
        stale_maps, pending_maps, doomed = _stale_sentinel_targets(api, name)
        if doomed:
            # A scene someone layered into ANY
            # other map is not ours to cascade away - keep it and say so. The
            # kept scene then rides the dedupe skip-fallback below if the
            # fresh search reselects its asset (reattached, still
            # unrefreshable, and flagged [origin_unavailable] by the
            # seed-end refresh report) - visible partial repair over silent
            # imagery loss in an unrelated map. Rewiring the other map's
            # layer to the replacement was rejected: mutating a map this
            # seeder does not own is the same overreach in a different coat.
            stale_set = set(stale_maps + pending_maps)
            for m in api.list_all_maps():
                if m["id"] in stale_set or not doomed:
                    continue
                for layer in api.get_map(m["id"]).get("layers", []):
                    ds_id = layer.get("dataset_id")
                    if ds_id in doomed:
                        print(
                            f"  [force] keeping scene {doomed[ds_id]!r} - "
                            f"also layered in map {m.get('name', m['id'])!r}"
                        )
                        doomed.pop(ds_id)
        # Preflight - runs on the FINAL doomed set, after the
        # shared-scene exclusions, and before anything is deleted.
        href_to_title = {it["data_asset_href"]: it["title"] for it in items}
        conflicts = []
        for d in api.list_all_datasets():
            if d.get("source_format") != "stac":
                continue
            held = ((d.get("origin_ref") or {}).get("asset_href")) or d.get(
                "source_url"
            )
            if held not in href_to_title:
                continue
            if d["id"] in doomed:
                continue  # about to be deleted - this href is freed
            if (
                d.get("created_by") == api.user_id
                and d.get("title") == href_to_title[held]
            ):
                # Own + seeder-titled: resolvable. Record WHICH row holds the
                # href so the skipped-result resolution below can bind to it
                # directly - a newer same-titled own row would win the
                # by-title lookup and attach the wrong data.
                resolved_by_href[held] = d["id"]
                continue
            conflicts.append(d)
        if conflicts:
            names = ", ".join(
                f"{d['title']!r} (owner "
                f"{d.get('created_by_display') or d.get('created_by') or 'none'})"
                for d in conflicts[:4]
            )
            raise RuntimeError(
                f"force recreate aborted BEFORE deleting anything: "
                f"{len(conflicts)} selected scene(s) are held by datasets "
                f"this rebuild can neither delete nor resolve (foreign, "
                f"ownerless, or own-but-renamed/manual) - they would "
                f"dedupe-skip and leave the rebuilt map incomplete: {names}"
            )
        retained_rows.extend(
            _clear_stale_sentinel(
                api, name, doomed, stale_maps, pending_maps, force, force_pinned
            )
        )
    print(f"  importing {len(items)} TCI COGs by reference (no download)...")
    results = api.stac_import(SENTINEL_STAC, items, visibility="public")
    errored = [x for x in results if x.get("status") == "error"]
    if errored:
        detail = "; ".join(x.get("error") or x.get("item_id", "?") for x in errored)
        raise RuntimeError(
            f"{len(errored)}/{len(results)} STAC imports failed: {detail}"
        )
    # 'created' results carry dataset_id; 'skipped' (already imported - the
    # backend dedupes on source_url, so --force cannot re-create them) resolve
    # to the row the force preflight proved holds the asset, falling back to
    # the title we assigned. The href binding comes first because titles are
    # not unique: a newer same-titled own row would win the by-title lookup
    # and attach the wrong data to the map.
    id_to_title = {it["id"]: it["title"] for it in items}
    id_to_label = {it["id"]: _sentinel2_layer_label(it) for it in items}
    id_to_href = {it["id"]: it["data_asset_href"] for it in items}
    by_title = None
    scenes = []  # (dataset_id, layer label)
    pinned_dataset_id = None
    for x in results:
        item_id = x.get("item_id")
        if x.get("dataset_id"):
            scenes.append((x["dataset_id"], id_to_label.get(item_id, "?")))
            if item_id == PINNED_HARBOR_SCENE_ID:
                pinned_dataset_id = x["dataset_id"]
        elif x.get("status") == "skipped":
            held_id = resolved_by_href.get(id_to_href.get(item_id, ""))
            if held_id:
                scenes.append((held_id, id_to_label.get(item_id, "?")))
                if item_id == PINNED_HARBOR_SCENE_ID:
                    pinned_dataset_id = held_id
                continue
            if by_title is None:
                by_title = api.datasets_by_title()
            existing = by_title.get(id_to_title.get(item_id, ""))
            if existing and item_id == PINNED_HARBOR_SCENE_ID:
                # A title match alone is not proof of origin: an unrelated or
                # repointed row of this account's could carry the same
                # generated title. Confirm it before trusting it with the
                # pinned imagery.
                origin = api.get_dataset(existing).get("origin_ref") or {}
                if origin.get("item_id") != PINNED_HARBOR_SCENE_ID and origin.get(
                    "asset_href"
                ) != id_to_href.get(item_id):
                    continue  # leave pinned_dataset_id unset; the check below raises
                pinned_dataset_id = existing
            if existing:
                scenes.append((existing, id_to_label.get(item_id, "?")))
    if not scenes:
        raise RuntimeError(
            "STAC import resolved no dataset_ids (skipped items not found by "
            "title); remove the existing Sentinel-2 datasets and retry"
        )
    if pinned_dataset_id is None:
        # A resolved scene set is not enough on its own: every OTHER tile
        # could succeed while this one, skipped and unresolvable by href or
        # title (held by a foreign or renamed row), silently drops out.
        raise RuntimeError(
            f"pinned Sentinel-2 scene {PINNED_HARBOR_SCENE_ID!r} was skipped "
            "by the STAC import and could not be resolved by href or title; "
            "the map geolens-examples pins would be missing this scene"
        )
    layers = [
        {
            "dataset_id": ds_id,
            "sort_order": i,  # newest first = on top (results are date-desc)
            "opacity": 1.0,
            "display_name": f"Sentinel-2 - {label}",
            "layer_type": "raster_geolens",
            # true color = NO render_mode, no paint (default RGB path).
            "style_config": {"builder": {}},
        }
        for i, (ds_id, label) in enumerate(scenes)
    ]
    # Under a pinned repair the row the examples link is
    # reused instead of created. Resolved through list_maps(), which is what
    # every other pass in this seeder already targets (the globe projection,
    # the styling pass and the prune classifier all read it) - repairing a
    # different row would leave the seeder disagreeing with itself. Where an
    # older --force left duplicates under this name, list_maps() picks the
    # newest-created one; if the gallery links an older duplicate, that is a
    # by-hand reconciliation this seeder cannot make for you.
    #
    # Re-resolved HERE rather than carried down from the check at the top: the
    # STAC search and import sit in between, and a row that disappeared in that
    # window has no id left to preserve, so falling through to create_map is
    # the honest outcome rather than a KeyError.
    #
    # "Share links survive" is exact, and worth being exact about: the map row,
    # its uuid, its public /maps/{id} URL and any embed-token ROW are all still
    # there afterwards (verified on a dev instance: same id, same created_at,
    # same token id and hint). What a re-import cannot preserve is an embed
    # token's SCOPE - scoped_dataset_ids is a snapshot of the map's layers at
    # mint time (see build_embed_demo), so it still names the scenes this run
    # deleted and authorizes nothing. Re-mint the token if one is in use. Under
    # --force-pinned the token would not survive at all, so this is the better
    # end of a trade, not a clean one.
    rows = _rows_to_rebind(
        api.list_maps().get(name) if keep_pinned_row else None, retained_rows
    )
    if rows:
        print(
            f"  [pinned] reusing {len(rows)} existing row(s) "
            f"(ids and share links survive): {', '.join(rows)}"
        )
    else:
        rows = [
            api.create_map(
                name,
                "Recent low-cloud Sentinel-2 true-color scenes over New York, "
                "streamed by reference from the AWS Earth Search open-data "
                "archive - no file was downloaded to build this map; Titiler "
                "reads the cloud-optimized GeoTIFFs straight from S3, newest "
                "scene on top. ESA Copernicus / Element84 Earth Search.",
            )
        ]
    map_id = _rebind_pinned_rows(
        api,
        rows,
        name,
        layers,
        {
            "visibility": "public",
            "center_lng": -73.97,
            "center_lat": 40.72,
            "zoom": 10.2,
            "pitch": 0,
            "bearing": 0,
            "basemap_style": "openfreemap-positron",
            "show_basemap_labels": True,
        },
    )
    print(f"  -> map {map_id}  ({len(scenes)} scenes)")
    return map_id


# A tiny inline private dataset for the embed-token capability demo (no external
# fetch so it is fully reproducible).
PRIVATE_VIP_FC = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {"name": "HQ - Manhattan", "tier": "gold"},
            "geometry": {"type": "Point", "coordinates": [-73.9857, 40.7484]},
        },
        {
            "type": "Feature",
            "properties": {"name": "Field office - Brooklyn", "tier": "silver"},
            "geometry": {"type": "Point", "coordinates": [-73.9442, 40.6782]},
        },
    ],
}


def build_embed_demo(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """Private-dataset embed-token capability demo. A PUBLIC share URL is
    impossible with a private dataset (publishing the map 400s), so the map
    stays PRIVATE and the X-Embed-Token header grants scoped tile access."""
    name = "Private Embed Demo"
    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        return _announce_kept_map(name, force)
    print("\n[embed] private-dataset embed-token demo")
    priv_ds = api.ingest_geojson(
        "vip_sites_private.geojson",
        json.dumps(PRIVATE_VIP_FC).encode(),
        "Private Embed Demo - VIP Sites",
        "A private dataset shown ONLY to holders of a scoped embed token "
        "(X-Embed-Token). Demonstrates token-gated access to non-public data.",
        visibility="private",
    )
    map_id = api.create_map(
        name,
        "A private map (kept unpublished) used to mint a scoped embed token "
        "over a private dataset.",
    )
    layer = api.add_layer(
        map_id,
        {
            "dataset_id": priv_ds,
            "sort_order": 0,
            "opacity": 1.0,
            "display_name": "VIP sites (private)",
            "paint": {
                "circle-color": "#ff3b30",
                "circle-radius": 7,
                "circle-stroke-color": "#ffffff",
                "circle-stroke-width": 1.5,
            },
        },
    )
    table_name = layer.get("dataset_table_name")
    # scoped_dataset_ids is a SNAPSHOT of the map's layers at mint time -> the
    # layer is added BEFORE minting. raw_token is returned ONLY here.
    tok = api.mint_embed_token(map_id, "Showcase - private embed demo")
    raw = tok.get("raw_token")
    print(f"  embed token (private dataset): {raw}")
    print(f"  scoped datasets: {tok.get('scoped_dataset_ids')}")
    print(f"  expires: {tok.get('expires_at')}")
    if table_name and raw:
        print("  demo: this serves the PRIVATE dataset with NO login:")
        print(
            f"    curl -H 'X-Embed-Token: {raw}' "
            f"{api.base}/api/tiles/data.{table_name}/12/1205/1539.pbf"
        )
    return map_id


# Collection membership: dataset TITLES per collection. Missing titles (e.g.
# terrain skipped) are silently ignored; add_to_collection is idempotent, so
# membership tops up on every run.
COLLECTIONS = {
    "Restless Planet": (
        # Worded for the STAC surface as much as for the catalog. STAC exposes
        # only a collection's RASTER members, so the description lists what the
        # collection HOLDS without promising earthquakes or eruptions to a STAC
        # client that could see neither.
        # No "live" here, deliberately. This text is written by a pass that
        # runs whether or not the service conversion succeeded, and unlike the
        # map notes it has no natural gate to hang on - a collection is a label
        # over datasets, not a view of one. Describing WHAT the collection
        # holds rather than HOW it is delivered is true of every instance,
        # which is the same trick that keeps the hurricane map name honest.
        "The physical earth: recent earthquakes, volcanic eruptions, plate "
        "boundaries and meteorite falls, plus Atlantic hurricane tracks and "
        "the datasets built from them that show which coastal regions the "
        "major storms reach. Global relief and alpine terrain rasters sit "
        "alongside as the ground it all plays out on.",
        [
            QUAKES_TITLE,
            "Tectonic Plate Boundaries (PB2002)",
            "Significant Volcanic Eruptions (NCEI, 4360 BC-present)",
            "Atlantic Hurricane Tracks (HURDAT2, majors since 1950)",
            "Major Hurricane Tracks (Cat 3+ legs, one per storm)",
            "Major Hurricane Corridors (100 km buffer)",
            "Coastal Regions Inside a Major Hurricane Corridor",
            "Hurricane Exposure by Coastal Region",
            "Meteorite Landings (Meteoritical Society)",
            "ETOPO 2022 Global Relief (60 arc-second)",
            SWISSALTI_MOSAIC_TITLE,
            MATTERHORN_TERRAIN_TITLE,
            COPERNICUS_FILL_TITLE,
        ],
    ),
    "Human World": (
        "The built world and its changing canopy: Manhattan's skyline and "
        "subway, an East Village canopy study, world cities, and New York imagery.",
        [
            "Manhattan Building Heights",
            "NYC Subway Lines (MTA)",
            "NYC Subway Stations (MTA)",
            CITY_SHADE_SOURCE,
            CITY_SHADE_WINDOW,
            CITY_SHADE_RESULT,
            "World Major Cities (500k+)",
            "World Countries (Natural Earth 1:50m)",
            "New York Median Household Income by County",
            STATES_TITLE,
            "Atlantic Basin Regions (Natural Earth admin-1)",
        ],
    ),
    "Client Connections": (
        "Two sample datasets for desktop and 3D clients: a LiDAR point cloud "
        "of Autzen Stadium in Oregon and four 3D building tiles of central "
        "Amsterdam. Each dataset page previews its data and gives the address "
        "an external client opens; the map builder does not layer them.",
        [COPC_TITLE, TILES3D_TITLE],
    ),
}

# Members chosen by dataset-title prefix, for datasets made one per scene.
COLLECTION_TITLE_PREFIXES = {"Human World": ("Sentinel-2 TCI ",)}


def build_collections(api: Api, force: bool = False, force_pinned: bool = False) -> str:
    """Reuse the three collection names and update descriptions and membership.

    STAC exposes only raster members, so descriptions describe the collection's
    contents without promising every member on every discovery surface.
    """
    print("\n[collections] themed dataset groups")
    existing = {c["name"]: c for c in api.list_collections()}
    titles = dict(api.datasets_by_title())
    if STATES_TITLE not in titles and STATES_TITLE_LEGACY in titles:
        titles[STATES_TITLE] = titles[STATES_TITLE_LEGACY]
    ids = []
    stale: list[str] = []
    for cname, (desc, wanted) in COLLECTIONS.items():
        if cname == "Client Connections" and not any(title in titles for title in wanted):
            continue
        current = existing.get(cname)
        if current is None:
            coll_id = api.create_collection(cname, desc)
        else:
            coll_id = current["id"]
            # Compared before writing, the way every other migration in this
            # script is: an unconditional PATCH would bump updated_at on every
            # seed and reorder any listing sorted by it.
            if current.get("description") != desc:
                try:
                    api.update_collection(coll_id, description=desc)
                    print(f"  updated description: {cname}")
                except httpx.HTTPStatusError as e:
                    print(
                        f"  ! could not update {cname!r} description: {e}",
                        file=sys.stderr,
                    )
                    stale.append(cname)
        prefixes = COLLECTION_TITLE_PREFIXES.get(cname, ())
        member_ids = [titles[t] for t in wanted if t in titles] + [
            titles[t] for t in sorted(titles) if t.startswith(prefixes)
        ]
        added = api.add_to_collection(coll_id, member_ids) if member_ids else 0
        print(f"  {cname}: +{added} datasets ({len(member_ids)} referenced)")
        ids.append(coll_id)
    if stale:
        raise RuntimeError(f"collection descriptions not updated: {', '.join(stale)}")
    return ids[0] if ids else "(none)"


# Per-dataset catalog metadata for the hand-seeded showcase datasets. The
# ingest flow (ingest_geojson / manifest) only sets title + summary, so every
# one of these defaulted to license "proprietary" with zero keywords - which
# reads as a proprietary raster dump and contradicts the open sources their
# own summaries cite (proprietary licenses and empty keyword facets on
# the demo).
# Licenses are each dataset's real upstream terms; keywords power the faceted-
# search sidebar.
#
# Beyond license + keywords, each entry may carry the provenance fields the
# catalog, the DCAT/ISO exports and the metadata-quality score all read:
#
#   source_organization  who published it. Left UNSET on the three
#                        analysis-derived datasets - they are computed products
#                        of this instance, no outside body published them, and
#                        their provenance panel already names the operation
#                        chain that did. Naming NOAA there would credit an
#                        organisation for a number GeoLens calculated.
#   source_url           the human-facing landing page, not the download URL:
#                        it is what a catalog visitor should follow to the
#                        authoritative source.
#   update_frequency     an ISO 19115 MD_MaintenanceFrequencyCode, and NOT free
#                        text - a CHECK constraint (chk_records_update_frequency)
#                        rejects anything outside continual / daily / weekly /
#                        monthly / quarterly / biannually / annually / asNeeded /
#                        irregular / notPlanned / unknown. Omitted wherever the
#                        honest answer is not one of those.
#   data_vintage_start   temporal coverage, ISO dates, and set ONLY where the
#   data_vintage_end     source states one. A guessed vintage is worse than an
#                        absent one: it is indistinguishable from a real one.
#                        The HURDAT2 datasets carry a START and no END for that
#                        reason. 1950 is a floor this script imposes itself
#                        (min_year), so it is true of whatever release is
#                        loaded. The end is NOT knowable here: a plain seed
#                        reuses the existing datasets by title and never
#                        downloads, so an instance seeded before the 2025 bump
#                        still holds 2024 data while this pass runs. Stamping
#                        2025 would advertise a season the data does not have
#                        until --refresh-hurdat2 has actually run.
#   theme_category       ISO 19115 MD_TopicCategoryCode values, which drive the
#                        theme facet and the DCAT theme export.
SHOWCASE_METADATA: dict[str, dict] = {
    COPC_TITLE: {
        "summary": (
            "Classified LiDAR around Autzen Stadium in Eugene, Oregon: "
            "10,653,336 points in COPC, horizontal EPSG:2992 and NAVD88 height "
            "in US feet. GeoLens serves byte ranges; use the pointcloud URL on "
            "this page in an external COPC client, and the page draws the points "
            "itself. The map builder does not layer point clouds. Acquisition "
            "date is unverified."
        ),
        "license": "PDAL/data sample (CC BY 4.0)",
        "attribution": "PDAL/data contributors, CC BY 4.0",
        "keywords": ["copc", "lidar", "point cloud", "autzen stadium"],
        "source_organization": "PDAL/data",
        "source_url": "https://github.com/PDAL/data/tree/main/autzen",
        "update_frequency": "notPlanned",
        "theme_category": ["elevation"],
    },
    TILES3D_TITLE: {
        "summary": (
            "Four 3DBAG building tiles near central Amsterdam, pinned to the "
            "2025-09-03 release. The models have uniform colors and no textures. "
            "This page draws the tileset, and GeoLens serves its URL for an "
            "external 3D Tiles client. The map builder does not layer 3D Tiles."
        ),
        "license": "3DBAG (CC BY 4.0)",
        "attribution": "© 3DBAG by tudelft3d and 3DGI; extracted four-tile subset",
        "keywords": ["3d tiles", "buildings", "amsterdam", "3dbag"],
        "source_organization": "3DBAG",
        "source_url": "https://docs.3dbag.nl/en/delivery/webservices/",
        "update_frequency": "notPlanned",
        "theme_category": ["structure"],
    },
    STATES_TITLE: {
        "summary": STATES_SUMMARY,
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": ["states", "provinces", "boundaries", "natural earth"],
        "source_organization": "Natural Earth",
        "source_url": (
            "https://www.naturalearthdata.com/downloads/50m-cultural-vectors/"
            "50m-admin-1-states-provinces/"
        ),
        "update_frequency": "asNeeded",
        "theme_category": ["boundaries"],
    },
    CITY_SHADE_SOURCE: {
        "summary": (
            "NYC 2010-2017 tree-canopy change polygons externally clipped to "
            "a bounded East Village rectangle. This source is larger than "
            "the Tompkins Square study window used for the GeoLens analysis."
        ),
        "license": "NYC Open Data Terms of Use (unrestricted reuse)",
        "keywords": ["tree canopy", "change", "east village", "2010", "2017"],
        "source_organization": "NYC OTI and University of Vermont",
        "attribution": "NYC OTI and University of Vermont",
        "source_url": "https://data.cityofnewyork.us/d/by9k-vhck",
        "data_vintage_start": "2010-01-01",
        "data_vintage_end": "2017-12-31",
        "update_frequency": "notPlanned",
        "theme_category": ["environment"],
    },
    CITY_SHADE_WINDOW: {
        "license": "GeoLens demo study area (CC0)",
        "attribution": "Study window drawn in GeoLens for this demo; not an official boundary",
        "keywords": ["study window", "tompkins square", "canopy"],
        "source_organization": "GeoLens demo",
        "update_frequency": "notPlanned",
        "theme_category": ["boundaries"],
    },
    CITY_SHADE_RESULT: {
        "license": "NYC Open Data Terms of Use (unrestricted reuse)",
        "keywords": ["tree canopy", "gain", "loss", "analysis", "clip"],
        "source_organization": "NYC OTI and University of Vermont",
        "attribution": "NYC OTI and University of Vermont",
        "source_url": "https://data.cityofnewyork.us/d/by9k-vhck",
        "data_vintage_start": "2010-01-01",
        "data_vintage_end": "2017-12-31",
        "update_frequency": "notPlanned",
        "theme_category": ["environment"],
    },
    "World Countries (Natural Earth 1:50m)": {
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": ["countries", "boundaries", "admin-0", "natural earth"],
        "source_organization": "Natural Earth",
        "source_url": "https://www.naturalearthdata.com/",
        "update_frequency": "asNeeded",
        "theme_category": ["boundaries"],
    },
    "World Rivers & Lake Centerlines (Natural Earth 1:50m)": {
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": ["rivers", "hydrology", "water", "water bodies", "natural earth"],
        "source_organization": "Natural Earth",
        "source_url": "https://www.naturalearthdata.com/",
        "update_frequency": "asNeeded",
        "theme_category": ["inlandWaters"],
    },
    "World Lakes & Reservoirs (Natural Earth 1:50m)": {
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": ["lakes", "hydrology", "water", "water bodies", "reservoirs"],
        "source_organization": "Natural Earth",
        "source_url": "https://www.naturalearthdata.com/",
        "update_frequency": "asNeeded",
        "theme_category": ["inlandWaters"],
    },
    "World Major Cities (500k+)": {
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": ["cities", "populated places", "urban", "natural earth"],
        "source_organization": "Natural Earth",
        "source_url": "https://www.naturalearthdata.com/",
        "update_frequency": "asNeeded",
        "theme_category": ["location", "society"],
    },
    "Manhattan Building Heights": {
        "license": "NYC Open Data (public domain)",
        "keywords": ["buildings", "3d", "heights", "manhattan", "nyc"],
        "source_organization": "NYC Open Data",
        "attribution": "NYC Open Data, NYC Office of Technology and Innovation",
        "source_url": (
            "https://data.cityofnewyork.us/Housing-Development/"
            "Building-Footprints/5zhs-2jue"
        ),
        "theme_category": ["structure"],
        "update_frequency": "asNeeded",
    },
    # PINNED: this title derives the table name data.nyc_subway_lines_mta, which
    # is referenced from outside this repo. Metadata only - never retitle.
    "NYC Subway Lines (MTA)": {
        "license": "MTA open data (data.ny.gov)",
        "keywords": ["subway", "transit", "mta", "nyc", "rail"],
        "source_organization": "MTA via NY State Open Data",
        "attribution": "MTA via NY State Open Data",
        "source_url": "https://data.ny.gov/Transportation/MTA-Subway-Lines/s692-irgq",
        "theme_category": ["transportation"],
        "update_frequency": "asNeeded",
    },
    # PINNED by dataset id from outside this repo. Metadata only.
    "NYC Subway Stations (MTA)": {
        "license": "MTA open data (data.ny.gov)",
        "keywords": [
            "subway",
            "stations",
            "transit",
            "mta",
            "nyc",
            "ada",
            "accessibility",
        ],
        "source_organization": "MTA via NY State Open Data",
        "attribution": "MTA via NY State Open Data",
        "source_url": (
            "https://data.ny.gov/Transportation/MTA-Subway-Stations/39hk-dx4f"
        ),
        "theme_category": ["transportation"],
        "update_frequency": "asNeeded",
    },
    "New York Median Household Income by County": {
        "license": "USDA ERS, from US Census Bureau ACS 2017-21 (US public domain)",
        "attribution": (
            "USDA Economic Research Service, Atlas of Rural and Small-Town "
            "America (US Census Bureau ACS 2017-21)"
        ),
        "summary": INCOME_SUMMARY,
        "keywords": ["census", "income", "demographics", "acs", "new york"],
        "source_organization": "USDA Economic Research Service",
        "source_url": (
            "https://www.ers.usda.gov/data-products/"
            "atlas-of-rural-and-small-town-america/"
        ),
        # The ACS five-year estimates ship on an annual cadence, and the
        # 2017-21 window is the one this extract states.
        "update_frequency": "annually",
        "data_vintage_start": "2017-01-01",
        "data_vintage_end": "2021-12-31",
        "theme_category": ["society", "economy"],
    },
    QUAKES_TITLE: {
        "license": "USGS Earthquake Hazards Program (US public domain)",
        "attribution": "USGS Earthquake Hazards Program",
        "keywords": ["earthquakes", "seismic", "usgs", "hazards", "magnitude"],
        "source_organization": "USGS",
        "source_url": "https://earthquake.usgs.gov/earthquakes/map/",
        "theme_category": ["geoscientificInformation"],
        # Everything above is true of this dataset whatever it currently holds.
        # Everything in `gated` describes a LIVE SERVICE, and is written only
        # when the dataset is observably reading from one. "continual" is the
        # honest maintenance code for a service that re-publishes as events
        # land, and it is a lie about a static upload. No vintage either way:
        # the window is a rolling 30 days, so any date is wrong the next day.
        "requires_origin": "service",
        "gated": {
            "update_frequency": "continual",
            "summary": QUAKE_SUMMARIES[QUAKES_TITLE],
        },
    },
    "Tectonic Plate Boundaries (PB2002)": {
        "license": "Free for research use with citation (Bird, 2003)",
        "attribution": (
            "Bird, P. (2003), An updated digital model of plate boundaries, "
            "Geochemistry, Geophysics, Geosystems, 4(3)"
        ),
        "keywords": ["plate tectonics", "geology", "boundaries", "pb2002"],
        "source_organization": "Peter Bird (PB2002), via Nordpil",
        "source_url": "https://github.com/fraxen/tectonicplates",
        # A 2003 publication with no successor planned - which is what
        # notPlanned means, and is more useful than leaving it unknown.
        "update_frequency": "notPlanned",
        "theme_category": ["geoscientificInformation"],
    },
    "Significant Volcanic Eruptions (NCEI, 4360 BC-present)": {
        "license": "NOAA NCEI (US public domain)",
        "attribution": "NOAA NCEI / World Data Service for Geophysics",
        "keywords": ["volcanoes", "eruptions", "hazards", "geology", "ncei"],
        "source_organization": "NOAA NCEI",
        "source_url": (
            "https://www.ngdc.noaa.gov/hazel/view/hazards/volcano/event-search"
        ),
        # No vintage: coverage starts in 4360 BC and the date columns cannot
        # hold a BCE year.
        "theme_category": ["geoscientificInformation"],
        "update_frequency": "irregular",
    },
    HURDAT2_TRACKS_TITLE: {
        "license": "NOAA NHC HURDAT2 (US public domain)",
        "keywords": [
            "hurricanes",
            "tropical cyclones",
            "noaa",
            "hurdat2",
            "storms",
        ],
        "source_organization": "NOAA National Hurricane Center",
        "attribution": "NOAA National Hurricane Center (HURDAT2)",
        "source_url": "https://www.nhc.noaa.gov/data/#hurdat",
        # NHC cuts one best-track revision per year, after the season closes.
        "update_frequency": "annually",
        "data_vintage_start": "1950-01-01",
        "theme_category": ["climatologyMeteorologyAtmosphere"],
    },
    HURDAT2_LEGS_TITLE: {
        "summary": HURDAT2_LEGS_SUMMARY,
        "license": "NOAA NHC HURDAT2 (US public domain)",
        "keywords": [
            "hurricanes",
            "tropical cyclones",
            "noaa",
            "hurdat2",
            "major hurricane",
        ],
        "source_organization": "NOAA National Hurricane Center",
        "attribution": "NOAA National Hurricane Center (HURDAT2)",
        "source_url": "https://www.nhc.noaa.gov/data/#hurdat",
        "update_frequency": "annually",
        "data_vintage_start": "1950-01-01",
        "theme_category": ["climatologyMeteorologyAtmosphere"],
    },
    "Atlantic Basin Regions (Natural Earth admin-1)": {
        "license": "Natural Earth (public domain)",
        "attribution": "Natural Earth",
        "keywords": [
            "admin-1",
            "boundaries",
            "coastal",
            "atlantic",
            "caribbean",
            "natural earth",
        ],
        "source_organization": "Natural Earth",
        "source_url": "https://www.naturalearthdata.com/",
        "update_frequency": "asNeeded",
        "theme_category": ["boundaries"],
    },
    # The three derived datasets. Summaries are written by _get_or_analyze at
    # materialize time (only the enrich pass's license + keywords are left);
    # lineage_summary is deliberately untouched here - the analysis API wrote
    # the real one, and it is the sentence the provenance panel shows.
    #
    # source_organization is deliberately UNSET on all three: no outside body
    # published them, GeoLens computed them, and the provenance panel already
    # names the operation chain. attribution credits the inputs' publishers
    # for their data, which is not a claim that they published the result. The
    # vintage IS set, because it is a real property of the inputs rather than a
    # guess - these cover exactly the HURDAT2 seasons the corridors were
    # buffered from.
    "Major Hurricane Corridors (100 km buffer)": {
        "license": "Derived in GeoLens from NOAA NHC HURDAT2 (US public domain)",
        "attribution": "NOAA National Hurricane Center (HURDAT2)",
        "keywords": ["hurricanes", "buffer", "analysis", "derived", "corridor"],
        "data_vintage_start": "1950-01-01",
        "theme_category": ["climatologyMeteorologyAtmosphere"],
        "update_frequency": "annually",
    },
    "Coastal Regions Inside a Major Hurricane Corridor": {
        "license": (
            "Derived in GeoLens from NOAA NHC HURDAT2 and Natural Earth "
            "(both public domain)"
        ),
        "attribution": "NOAA National Hurricane Center (HURDAT2); Natural Earth",
        "keywords": ["hurricanes", "intersect", "analysis", "derived", "exposure"],
        "data_vintage_start": "1950-01-01",
        "theme_category": ["climatologyMeteorologyAtmosphere", "boundaries"],
        "update_frequency": "annually",
    },
    "Hurricane Exposure by Coastal Region": {
        "summary": EXPOSURE_SUMMARY,
        "license": (
            "Derived in GeoLens from NOAA NHC HURDAT2 and Natural Earth "
            "(both public domain)"
        ),
        "keywords": [
            "hurricanes",
            "exposure",
            "dissolve",
            "analysis",
            "derived",
            "coastal",
        ],
        "attribution": "NOAA National Hurricane Center (HURDAT2); Natural Earth",
        "data_vintage_start": "1950-01-01",
        "theme_category": ["climatologyMeteorologyAtmosphere", "boundaries"],
        "update_frequency": "annually",
    },
    "Meteorite Landings (Meteoritical Society)": {
        "license": "NASA open data (public domain)",
        "keywords": ["meteorites", "impacts", "nasa", "meteoritical society"],
        "source_organization": "NASA / The Meteoritical Society",
        "attribution": "NASA / The Meteoritical Society",
        "source_url": "https://www.lpi.usra.edu/meteor/metbull.php",
        "theme_category": ["geoscientificInformation"],
        "update_frequency": "asNeeded",
    },
    "Matterhorn Climbing Routes": {
        "license": "(C) OpenStreetMap contributors (ODbL)",
        "keywords": ["climbing", "alpinism", "routes", "osm", "matterhorn"],
        "source_organization": "OpenStreetMap contributors",
        "attribution": "© OpenStreetMap contributors",
        "source_url": "https://www.openstreetmap.org/",
        "theme_category": ["location"],
        "update_frequency": "notPlanned",
    },
    "Matterhorn Peaks": {
        "license": "(C) OpenStreetMap contributors (ODbL)",
        "keywords": ["peaks", "summits", "mountains", "osm", "matterhorn"],
        "source_organization": "OpenStreetMap contributors",
        "attribution": "© OpenStreetMap contributors",
        "source_url": "https://www.openstreetmap.org/",
        "theme_category": ["location"],
        "update_frequency": "notPlanned",
    },
    "ETOPO 2022 Global Relief (60 arc-second)": {
        "summary": (
            "NOAA NCEI's ETOPO 2022 global relief model, combining land "
            "topography and ocean bathymetry. A 60 arc-second grid (about "
            "1.85 km at the equator) of 21,600 x 10,800 cells in WGS 84, with "
            "one float32 band of elevation in meters."
        ),
        "license": "US public domain (NOAA NCEI)",
        "keywords": ["bathymetry", "relief", "etopo", "global", "elevation"],
        "source_organization": "NOAA NCEI",
        "source_url": ("https://www.ncei.noaa.gov/products/etopo-global-relief-model"),
        # No vintage: ETOPO 2022 is a compilation of many source surveys, so
        # the release year is not the coverage the date fields would claim.
        "theme_category": ["elevation", "oceans"],
        "update_frequency": "irregular",
    },
    # PINNED by dataset id from outside this repo. Metadata only.
    SWISSALTI_MOSAIC_TITLE: {
        "summary": (
            "A 2 m digital elevation model of the Matterhorn region, mosaicked "
            "into one virtual raster from swisstopo's swissALTI3D lidar tiles "
            "in the Swiss LV95 grid (EPSG:2056). It is the terrain under the "
            "Matterhorn in 3D map, with heights in meters above sea level."
        ),
        "license": "swisstopo OGD",
        "keywords": ["terrain", "dem", "elevation", "swisstopo", "matterhorn"],
        "source_organization": "swisstopo",
        "attribution": "© swisstopo (swissALTI3D)",
        "source_url": ("https://www.swisstopo.admin.ch/en/height-model-swissalti3d"),
        "data_vintage_start": "2024-01-01",
        "data_vintage_end": "2024-12-31",
        "theme_category": ["elevation"],
        "update_frequency": "irregular",
    },
    MATTERHORN_TERRAIN_TITLE: {
        "summary": (
            "The Matterhorn's terrain in one virtual raster: swissALTI3D 2 m "
            "lidar tiles from swisstopo over Copernicus GLO-30 heights, both in "
            "the Swiss LV95 grid (EPSG:2056). swissALTI3D covers Switzerland "
            "only, so south of the border, just past the summit, the heights "
            "come from the coarser Copernicus model. It is the terrain under "
            "the Matterhorn in 3D map, in meters above sea level."
        ),
        "license": "swisstopo OGD; Copernicus DEM GLO-30 licence",
        "keywords": ["terrain", "dem", "elevation", "swisstopo", "copernicus", "matterhorn"],
        "source_organization": "swisstopo; European Space Agency (Copernicus)",
        "attribution": f"© swisstopo (swissALTI3D); {COPERNICUS_DEM_NOTICE}",
        "usage_constraints": COPERNICUS_DEM_LIABILITY,
        "source_url": ("https://www.swisstopo.admin.ch/en/height-model-swissalti3d"),
        "theme_category": ["elevation"],
        "update_frequency": "irregular",
    },
    COPERNICUS_FILL_TITLE: {
        "summary": (
            "Copernicus GLO-30 heights for the box around the Matterhorn, "
            "reprojected from the 1 arc-second tiles N45 E007 and N46 E007 to "
            "the Swiss LV95 grid (EPSG:2056) at 20 m. It fills the Italian side "
            "of the Matterhorn terrain, where swissALTI3D has no data."
        ),
        "license": "Copernicus DEM GLO-30 licence",
        "keywords": ["terrain", "dem", "elevation", "copernicus", "matterhorn"],
        "source_organization": "European Space Agency (Copernicus)",
        "attribution": COPERNICUS_DEM_NOTICE,
        "usage_constraints": COPERNICUS_DEM_LIABILITY,
        "source_url": "https://registry.opendata.aws/copernicus-dem/",
        "theme_category": ["elevation"],
        "update_frequency": "notPlanned",
    },
}

# Datasets the seeder creates one-per-item, so their titles carry a suffix and
# cannot be dict keys: the ~62 swissALTI3D DEM tiles and every imported
# Sentinel-2 scene. Matched by title PREFIX, and only after an exact-title
# lookup misses.
SHOWCASE_METADATA_BY_PREFIX: dict[str, dict] = {
    "swissALTI3D 2m ": {
        "license": "swisstopo OGD",
        "update_frequency": "irregular",
        "keywords": ["terrain", "dem", "elevation", "swisstopo", "matterhorn"],
        "source_organization": "swisstopo",
        "attribution": "© swisstopo (swissALTI3D)",
        "source_url": ("https://www.swisstopo.admin.ch/en/height-model-swissalti3d"),
        "data_vintage_start": "2024-01-01",
        "data_vintage_end": "2024-12-31",
        "theme_category": ["elevation"],
    },
    "Sentinel-2 TCI ": {
        "license": "Copernicus Sentinel data (ESA), free and open",
        "keywords": ["sentinel-2", "true-color", "imagery", "esa", "copernicus"],
        "source_organization": "ESA Copernicus via Element84 Earth Search",
        "source_url": "https://registry.opendata.aws/sentinel-2-l2a-cogs/",
        # Each imported scene is one dated acquisition, even though the
        # satellite constellation continues to collect new scenes.
        "update_frequency": "notPlanned",
        "theme_category": ["imageryBaseMapsEarthCover"],
        "from_title": _sentinel2_scene_fields,
    },
}


# The DatasetMeta fields the enrich pass forwards verbatim when a spec carries
# them. `keywords` is NOT here - keywords hang off the catalog record and go
# through their own endpoint - and neither is `summary`, which is handled
# separately because most specs deliberately leave the ingest-time one alone.
_ENRICH_PATCH_FIELDS = (
    "license",
    "attribution",
    "usage_constraints",
    "source_organization",
    "source_url",
    "update_frequency",
    "data_vintage_start",
    "data_vintage_end",
    "theme_category",
)


def _metadata_spec(title: str) -> dict | None:
    """The metadata spec for a dataset title, exact match before prefix match."""
    spec = SHOWCASE_METADATA.get(STATES_TITLE if title == STATES_TITLE_LEGACY else title)
    if spec is not None:
        return spec
    for prefix, prefix_spec in SHOWCASE_METADATA_BY_PREFIX.items():
        if title.startswith(prefix):
            return prefix_spec
    return None


def enrich_showcase_metadata(api: "Api", include_cambridge: bool = True) -> list[str]:
    """Backfill the catalog metadata the ingest flow does not set.

    License and keywords, plus the provenance fields that make a
    dataset legible in the catalog and exportable through DCAT/ISO:
    source_organization, source_url, update_frequency, the data vintage and the
    ISO theme categories. See SHOWCASE_METADATA for what each one means and why
    several are deliberately absent on some datasets.

    Idempotent: the PATCH is a plain overwrite of fields this file owns and
    keywords are added only when absent, so re-running never duplicates. Only
    datasets that actually exist are touched, so this composes with --only. Each
    dataset is isolated the same way the builders are - one flaky PATCH must not
    skip the rest. Returns the titles it could not write; only a guarded update
    fails on them.

    Safe on the three externally pinned datasets: a metadata PATCH does not
    touch a title, a table name or an id, which are the only things an outside
    reference depends on.

    Iterates every OWNED dataset rather than a title->newest-id map: titles are
    NOT unique (a --force reseed leaves same-titled predecessors, see
    datasets_by_title), and enriching only the newest would leave the older
    public duplicates still "proprietary"/keyword-less - the exact pollution
    this fixes. Every matching copy this account owns gets patched, and only
    those: a same-titled dataset belonging to someone else is not this
    seeder's to relicense (list_own_datasets).
    """
    unenriched: list[str] = []
    for ds in api.list_own_datasets():
        spec = _metadata_spec(ds["title"])
        if not spec:
            continue
        title, dataset_id = ds["title"], ds["id"]
        try:
            fields = {k: spec[k] for k in _ENRICH_PATCH_FIELDS if k in spec}
            if spec.get("summary"):
                fields["summary"] = spec["summary"]
            if spec.get("from_title"):
                fields.update(spec["from_title"](title))
            # Claims that are only true once the data really came from a given
            # origin are written only when the dataset OBSERVABLY has it. This
            # pass runs whether or not the builder that was supposed to make it
            # true succeeded, so "the seeder tried" is not evidence. The list
            # response can lag a service conversion committed moments earlier,
            # so a mismatch is rechecked against the dataset detail.
            gated = spec.get("gated")
            if gated:
                origin = ds.get("origin")
                if origin != spec.get("requires_origin"):
                    origin = api.dataset_origin(dataset_id)
                if origin == spec.get("requires_origin"):
                    fields.update(gated)
                else:
                    print(
                        f"  (holding origin-dependent metadata for {title!r}: "
                        f"origin is {origin!r}, not "
                        f"{spec.get('requires_origin')!r})"
                    )
            api.patch_dataset(dataset_id, **fields)
            record_id = api.dataset_record_id(dataset_id)
            have = api.existing_keywords(record_id)
            for kw in spec.get("keywords", ()):
                if kw not in have:
                    api.add_keyword(record_id, kw)
            print(f"  enriched metadata: {title}")
        except (httpx.HTTPStatusError, httpx.TimeoutException) as e:
            print(
                f"  WARNING: metadata enrich failed for {title!r}: {e}", file=sys.stderr
            )
            unenriched.append(title)
    # A guarded update's snapshot excludes the Cambridge datasets.
    if cambridge and include_cambridge:
        unenriched += cambridge.enrich_existing(api)
    return unenriched


# --- post-builder styling pass --------------------------------------------------
# Everything below runs AFTER the builders, over the maps that exist, for the
# reason apply_globe_projection documents: a builder skips a map it already
# found, so anything set only at creation time reaches a fresh instance and
# never an existing one - which is every instance that matters, the live demo
# included.

# Maps whose NOTES and DESCRIPTION assert that the quakes read from a live
# service. Both texts run through a pass that executes whether or not the
# conversion succeeded, so they are held back until the datasets observably
# read from one. The legend title, folder groups, pitch alignment and the
# popup repair are unaffected: none of them claims anything about liveness,
# and the popup has its own column-level gate.
MAP_TEXT_REQUIRES_LIVE_QUAKES = frozenset({"Restless Earth"})


def view_baseline_problems(api: "Api") -> list[str]:
    """Name maps whose camera matches neither its expected baseline nor the fix."""
    maps = api.list_maps()
    problems = []
    for name, fix in MAP_VIEW_FIXES.items():
        if name not in maps:
            continue
        current = api.get_map(maps[name])
        present = {field: current.get(field) for field in fix["wanted"]}
        if present not in (*_view_baselines(fix), fix["wanted"]):
            problems.append(f"{name} camera differs from its expected baseline")
    return problems


def _quakes_are_live(api: "Api") -> bool:
    """Observed evidence that every quake dataset Restless Earth can draw reads
    from the USGS service.

    Reads origin off each dataset rather than inferring it from "the builder
    ran" or "the rename happened". Both inferences have been wrong: the
    builder is isolated so a failure is invisible downstream, and the rename
    is itself gated on the conversion, which makes it a proxy rather than
    evidence. A retired heatmap copy counts while it exists, because the
    repair that moves its layers can be skipped or fail in the same run.

    False on any error: the claim being gated should only be published on
    positive proof.
    """
    try:
        dataset_id = api.datasets_by_title().get(QUAKES_TITLE)
        if dataset_id is None:
            return False
        drawn = [dataset_id, *_legacy_heat_copies(api)]
        return all(_is_usgs_binding(api, ds) for ds in drawn)
    except httpx.HTTPError:
        return False


# Map-level legend title + notes. The legend title names what the swatches
# measure; the note says what the map is and where the numbers came from.
MAP_LEGEND_AND_NOTES: dict[str, tuple[str, str]] = {
    "Restless Earth": (
        "Earthquake magnitude",
        "Earthquakes show the last successful snapshot of the USGS M2.5+ "
        "30-day service. Inspect its Source panel for the refresh time. "
        "Eruptions are NOAA NCEI significant events since 4360 BC, filtered "
        "to VEI 4+ or 100+ deaths. Boundaries are PB2002; relief is ETOPO 2022.",
    ),
    "Manhattan: A Century of Skyline": (
        "Skyline and subway",
        "Buildings are extruded to their surveyed roof height (NYC Open Data, "
        "feet converted to meters) and colored by construction year. Subway "
        "routes use official MTA colors, which the source feed does not "
        "carry. Stations fade in above zoom 12.5.",
    ),
    "The Matterhorn in 3D": (
        "Elevation",
        "Terrain is a VRT mosaic of swissALTI3D 2 m lidar tiles (swisstopo "
        "OGD) over the Copernicus GLO-30 elevation model, with a hillshade lit "
        "from the northwest and a hypsometric tint. swissALTI3D covers "
        "Switzerland only, so south of the Swiss border, just past the summit, "
        "the terrain is the coarser 30 m Copernicus model. The mosaic is served as terrain; its dataset page records the "
        "sources and access paths. Routes and peaks are OpenStreetMap, clipped "
        "to the area around the summit.",
    ),
    HURRICANE_MAP: (
        "Saffir-Simpson category",
        # No season named here on purpose: this note is written on every seed,
        # including on an instance whose tracks have not been refreshed to the
        # newest HURDAT2 release yet, and the map would then claim a season it
        # does not contain.
        "Every Atlantic storm since 1950 that reached Category 3, drawn as "
        "six-hourly segments colored by its intensity at that leg. Arrows "
        "mark direction of motion on Category 5 legs only. Source: NOAA NHC "
        "HURDAT2 best-track data.",
    ),
    "Everything That Fell From the Sky": (
        "Recovery type",
        "Every meteorite recovery, about 32,000 of them. "
        "Above 5,000 features the viewer switches to server-side cluster "
        "tiles, which is what the clustering here demonstrates. Source: NASA "
        "open data / The Meteoritical Society.",
    ),
    "New York From Orbit: Sentinel-2 by Reference": (
        "Sentinel-2 true color",
        "Fixed-date Sentinel-2 true-color acquisitions are referenced "
        "from the AWS Earth Search archive. Toggle them to compare coverage. "
        "The tile server reads their COGs from S3 at view time. ESA Copernicus "
        "via Element84.",
    ),
    EXPOSURE_MAP: (
        "Distinct major storms since 1950",
        "GeoLens buffered Category 3+ Atlantic storm legs since 1950 by "
        "100 km, intersected them with admin-1 regions, and dissolved by "
        "region. The fill counts distinct storms within that corridor. This "
        "historical screening measure is not a damage or future-risk forecast. "
        "Open the result dataset's provenance, or turn on the input tracks.",
    ),
    CITY_SHADE_MAP: (
        "Tree canopy change, 2010-2017",
        "NYC OTI's historical canopy polygons were externally clipped to a "
        "bounded East Village sample. GeoLens then clipped that source to "
        "the rectangular Tompkins Square study window. Green is gain, red "
        "is loss, and gray is no change. The rectangle is not a park boundary.",
    ),
}

# Layer display_name -> (folder group id, folder group name). Grouping is
# expressed by layers SHARING a folderGroupId, so the id is the real key and the
# name is what the stack shows. Only the two maps with enough layers to be worth
# folding are listed; a map absent here keeps a flat stack.
MAP_FOLDER_GROUPS: dict[str, dict[str, tuple[str, str]]] = {
    "Restless Earth": {
        "Earthquakes (last 30 days, by magnitude)": ("re-hazards", "Hazards"),
        "Major eruptions (VEI 4+ or 100+ deaths)": ("re-hazards", "Hazards"),
        "Quake intensity (heatmap)": ("re-hazards", "Hazards"),
        "Colliding boundaries (solid)": ("re-context", "Context"),
        "Spreading & sliding boundaries (dashed)": ("re-context", "Context"),
        "Major cities (by population)": ("re-context", "Context"),
        "Global relief (ETOPO 2022)": ("re-context", "Context"),
    },
    "The Matterhorn in 3D": {
        MATTERHORN_RELIEF_LAYER: ("mh-terrain", "Terrain"),
        "Climbing routes (OSM)": ("mh-routes", "Routes & Peaks"),
        "Route casing": ("mh-routes", "Routes & Peaks"),
        "Peaks": ("mh-routes", "Routes & Peaks"),
    },
}

# Circle layers that read better flat ON the globe than billboarded toward the
# camera. Both of these maps are globe-projected (GLOBE_PROJECTION_MAPS), which
# is the whole reason: a pitch-aligned circle lies on the sphere's surface.
MAP_PITCH_ALIGNED_CIRCLES: dict[str, tuple[str, ...]] = {
    "Restless Earth": ("Earthquakes (last 30 days, by magnitude)",),
    "Everything That Fell From the Sky": ("Meteorites (amber = seen falling)",),
}

# Stored layer settings that went WRONG when the quakes moved to the live
# service, keyed by map and layer display name. This is a repair table, not a
# style preference: an instance seeded before the conversion has a popup listing
# depth_km and time_utc, columns the service does not have and no refresh will
# restore, so the popup renders blank rows on the live demo. build_restless_earth
# writes the correct values on a NEW map and then returns early on an existing
# one, which is exactly the case this covers.
#
# Values come from the shared constants, so the builder and this repair cannot
# disagree about what "correct" is.
MAP_LAYER_STYLE_FIXES: dict[str, dict[str, dict]] = {
    "Manhattan: A Century of Skyline": {
        "Subway (official MTA colors)": {"fields": {"show_in_legend": False}},
    },
    "Restless Earth": {
        "Major cities (by population)": {
            "fields": {"label_config": CITY_LABEL_CONFIG},
        },
        "Major eruptions (VEI 4+ or 100+ deaths)": {"style": VOLCANO_SIZE_STYLE},
        "Earthquakes (last 30 days, by magnitude)": {
            # Gated on the columns actually being there. The conversion runs in
            # a builder, the builder is isolated so one failure cannot kill a
            # seed, and this pass runs afterwards regardless - so a transient
            # failure mid-conversion would otherwise leave an upload-origin
            # dataset carrying a popup that names service columns it does not
            # have. That is worse than the stale popup it replaced: the old one
            # showed real values, the new one would show blank rows. Applying
            # nothing is the correct outcome until the conversion succeeds.
            "requires_columns": ("depth_num", "event_time_utc_date_fmt"),
            "fields": {"popup_config": QUAKE_POPUP_CONFIG},
        },
        "Quake intensity (heatmap)": {
            # Deliberately NOT gated: this reads `mag`, which both the old
            # upload and the service carry, and a 2.5 floor over M4.5+ data is
            # simply inert rather than wrong.
            "paint": {"heatmap-weight": QUAKE_HEATMAP_WEIGHT},
        },
    },
    EXPOSURE_MAP: {
        EXPOSURE_LAYER_NAME: {"paint": {"fill-outline-color": EXPOSURE_OUTLINE_COLOR}},
        "Category 3+ storm legs (the buffered input)": {
            "fields": {"display_name": EXPOSURE_LEGS_NAME, "visible": True},
            "paint": EXPOSURE_LEGS_PAINT,
        },
        EXPOSURE_LEGS_NAME: {
            "fields": {"visible": True},
            "paint": EXPOSURE_LEGS_PAINT,
        },
        "Atlantic basin regions (hatched where no major storm passed within 100 km)": {
            "fields": {"display_name": BASIN_CONTEXT_NAME},
            "paint": BASIN_CONTEXT_PAINT,
        },
        BASIN_CONTEXT_NAME: {"paint": BASIN_CONTEXT_PAINT},
    },
    DASHBOARD_MAP: {
        "Earthquakes (last 30 days, by magnitude)": {"style": DASHBOARD_QUAKE_STYLE},
    },
    "Everything That Fell From the Sky": {
        "Meteorites (amber = seen falling)": {
            "style": {"colorLabel": "Recovery", "sizeLabel": "Mass (kg)"}
        },
    },
}

# The writable half of a layer response - what POST /maps/{id}/layers accepts.
# `id` and every dataset_*/is_*/tile_version field on the response is read-only.
_LAYER_WRITABLE_FIELDS = (
    "dataset_id",
    "display_name",
    "filter",
    "label_config",
    "layer_type",
    "layout",
    "opacity",
    "paint",
    "popup_config",
    "show_in_legend",
    "sort_order",
    "style_config",
    "visible",
)


def _restyle_layer(
    api: "Api",
    map_id: str,
    layer: dict,
    paint=None,
    builder=None,
    fields=None,
    style=None,
) -> None:
    """Apply a style delta to an EXISTING layer in place, keeping its id.

    The layer-diff update sends every writable field, not just the delta: a
    partial update can null style_config. The body is the layer's own state
    read back from the server, so only the keys in the delta differ.
    """
    body = {k: layer[k] for k in _LAYER_WRITABLE_FIELDS if layer.get(k) is not None}
    if fields:
        # Whole-value replacement, not a merge: these are settings like
        # popup_config whose old contents are the thing being corrected.
        body.update(fields)
    if paint:
        body["paint"] = {**(body.get("paint") or {}), **paint}
    if builder or style:
        style_config = {**(body.get("style_config") or {}), **(style or {})}
        if builder:
            style_config["builder"] = {
                **(style_config.get("builder") or {}),
                **builder,
            }
        body["style_config"] = style_config
    api.update_layer(map_id, {"id": layer["id"], **body})


def _basin_context_layer_body(regions_ds: str) -> dict:
    """The Atlantic basin regions as a hatched CONTEXT layer.

    The exposure map grades the regions a major storm actually reached, and
    without this layer there is no way to see what was offered to the intersect
    and did NOT survive it. The hatch is what keeps the two readable at once:
    it says "considered, not exposed" without competing with a graded fill for
    the same visual channel, which a second flat colour would.

    sort_order 2 puts it at the BOTTOM of the three layers - the viewer draws
    lower sort_order on top. fill-color rides alongside fill-pattern to tint the
    hatch; the builder treats those as mutually exclusive but the API does not,
    and paint's colour is what the tint resolver reads first.
    """
    return {
        "dataset_id": regions_ds,
        "sort_order": 2,
        "opacity": 1.0,
        "display_name": BASIN_CONTEXT_NAME,
        "show_in_legend": True,
        "paint": dict(BASIN_CONTEXT_PAINT),
        "popup_config": {"enabled": False},
        "style_config": {"builder": {}},
    }


def _ensure_basin_context_layer(api: "Api", map_id: str, layers: list) -> bool:
    """Add the hatched basin-regions context layer if the map has none."""
    regions_ds = api.datasets_by_title().get(
        "Atlantic Basin Regions (Natural Earth admin-1)"
    )
    if not regions_ds:
        return False
    if any(x.get("dataset_id") == regions_ds for x in layers):
        return False
    api.add_layer(map_id, _basin_context_layer_body(regions_ds))
    print(f"  + hatched basin-regions context layer on {EXPOSURE_MAP}")
    return True


def repair_quake_layers(api: "Api") -> bool:
    """Move this account's layers off the retired heatmap copies, then delete them.

    An instance seeded before the heat surface drew from the earthquake dataset
    holds a second binding of the USGS layer titled QUAKES_HEAT_LEGACY_TITLE,
    possibly more than one. A copy rebound to another service is left alone.
    Each layer over any other copy on a map this account owns is pointed at
    the earthquake dataset, keeping its id (see
    _repoint_quake_heat_layers). Nothing moves unless the earthquake dataset
    reads from the USGS layer itself, since a failed binding leaves a one-point
    stub under its title.

    Deleting a dataset deletes every layer over it, so a copy is deleted only
    by an admin, whose map listing includes other users' private maps, only
    when no map still draws from it, and only by its exact title. A copy that
    is kept is converted to the USGS service if it is still an upload. Returns
    True when anything changed; a second run changes nothing.
    """
    legacies = _legacy_heat_copies(api)
    if not legacies:
        print("  [ok] the quake heatmap draws from the earthquake dataset")
        return False
    quakes, _ = _find_under_either_title(
        api.datasets_by_title(), QUAKES_TITLE, QUAKES_TITLE_LEGACY
    )
    if quakes is None or quakes in legacies or not _is_usgs_binding(api, quakes):
        print(
            "  ! the earthquake dataset is missing or not bound to the USGS "
            "quake layer; the heatmap stays on its copy",
            file=sys.stderr,
        )
        return False
    legacies = _usgs_or_unbound_copies(api, legacies)
    owned = {
        listed["id"]
        for legacy in legacies
        for listed in api.dataset_maps(legacy)
        if listed.get("created_by_username") == api.username
    }
    changed = False
    for map_id in sorted(owned):
        changed |= _repoint_quake_heat_layers(api, map_id, set(legacies), quakes)
    if "admin" not in api.roles:
        print(
            f"  ! kept {QUAKES_HEAT_LEGACY_TITLE!r}: a non-admin account cannot "
            "see other users' private maps, so deleting it could remove their "
            "layers",
            file=sys.stderr,
        )
        kept = legacies
    else:
        kept = [x for x in legacies if not _delete_unused_heat_copy(api, x)]
        changed |= len(kept) < len(legacies)
    # A kept copy may still be drawn, so --refresh-quakes has to be able to
    # refresh it; on an instance older than the service binding it is still an
    # upload.
    for legacy in kept:
        changed |= convert_to_service(
            api, legacy, USGS_QUAKES_SERVICE, QUAKES_HEAT_LEGACY_TITLE
        )
    return changed


def _usgs_or_unbound_copies(api: "Api", legacies: list[str]) -> list[str]:
    """The heatmap copies the repair may touch: those bound to the USGS quake
    layer and those not bound to any service. A copy someone rebound to another
    service keeps its layers and is reported instead."""
    out = []
    for legacy in legacies:
        detail = api.dataset_detail(legacy)
        if detail.get("origin") == "service" and not _is_usgs_detail(detail):
            print(
                f"  ! left {QUAKES_HEAT_LEGACY_TITLE!r} ({legacy}) alone: it is "
                f"bound to {detail.get('origin_uri')!r}, not the USGS quake layer",
                file=sys.stderr,
            )
            continue
        out.append(legacy)
    return out


def _delete_unused_heat_copy(api: "Api", legacy: str) -> bool:
    """Delete one heatmap copy when no map draws from it; True when deleted."""
    still_used = api.dataset_maps(legacy)
    if still_used:
        names = ", ".join(repr(m.get("name")) for m in still_used)
        print(
            f"  ! kept {QUAKES_HEAT_LEGACY_TITLE!r} ({legacy}): still drawn on "
            f"{names}",
            file=sys.stderr,
        )
        return False
    api.delete_dataset(legacy, QUAKES_HEAT_LEGACY_TITLE)
    print(f"  - dataset: {QUAKES_HEAT_LEGACY_TITLE} ({legacy})")
    return True


def _repoint_quake_heat_layers(
    api: "Api", map_id: str, legacies: set, quakes: str
) -> bool:
    """Point one map's layers over *legacies* at *quakes*, keeping their ids.

    Only a full layer save can change a layer's dataset. It updates each sent
    id in place, so story scenes that name the layer keep working, but it drops
    dashboard widgets on a layer whose dataset changed, and the server revokes
    every embed token on the map once one is scoped to a dataset the map no
    longer draws. A map with either is left alone and the referrers named.
    Returns True when the map was saved.
    """
    current = api.get_map(map_id)
    layers = current.get("layers") or []
    moving = {x["id"] for x in layers if x.get("dataset_id") in legacies}
    if not moving:
        return False
    referrers = _repoint_referrers(api, map_id, current, moving, legacies)
    if referrers:
        print(
            f"  ! {current.get('name')}: {'; '.join(referrers)} would break; "
            "left on the heatmap copy",
            file=sys.stderr,
        )
        return False
    body = []
    for layer in layers:
        item = {k: layer[k] for k in _LAYER_WRITABLE_FIELDS if layer.get(k) is not None}
        item["id"] = layer["id"]
        if layer["id"] in moving:
            item["dataset_id"] = quakes
        body.append(item)
    api.replace_map_layers(map_id, body, current.get("updated_at"))
    print(f"  ~ {current.get('name')}: the heatmap now draws from {QUAKES_TITLE!r}")
    return True


def _repoint_referrers(
    api: "Api", map_id: str, current: dict, moving: set, legacies: set
) -> list[str]:
    """What repointing the *moving* layers off the *legacies* datasets would
    break: dashboard widgets that read those layers and active embed tokens
    scoped to one of those datasets, which a layer save revokes."""
    widgets = (current.get("dashboard_config") or {}).get("widgets") or []
    out = [
        f"dashboard widget {w.get('title') or w.get('id')}"
        for w in widgets
        if isinstance(w, dict) and w.get("layer_id") in moving
    ]
    # Expired tokens count: the server's revocation check reads is_active only.
    for token in api.map_embed_tokens(map_id):
        if not token.get("is_active"):
            continue
        if legacies & {str(d) for d in token.get("scoped_dataset_ids") or ()}:
            out.append(f"embed token {token.get('name') or token.get('token_hint')}")
    return out


def _repair_quake_layers_step(api: "Api", args, failed: dict) -> None:
    """Run repair_quake_layers for a full seed or --only restless, recording a
    failure in *failed*. A guarded update skips it: restore cannot bring back a
    deleted layer or dataset."""
    if args.only not in (None, "restless"):
        return
    if args.expected_state:
        print("\nLeaving the retired quake heatmap copy for a plain seed.")
        return
    print("\nMoving the quake heatmap onto the earthquake dataset...")
    # A conversion job that fails or times out raises from Api.poll; like a
    # builder, this step records it and lets the later passes run.
    try:
        repair_quake_layers(api)
    except (httpx.HTTPError, RuntimeError, TimeoutError) as e:
        print(f"\nERROR in [quake layers]: {e}", file=sys.stderr)
        failed["quake layers"] = str(e)


def _layer_style_delta(
    layer: dict, groups: dict, pitch_aligned: tuple, style_fixes: dict
) -> tuple[dict, dict, dict, dict, list]:
    """What needs to change on one layer, and why.

    Every branch compares against the layer's CURRENT value first, so a layer
    already carrying the right settings produces an empty delta and is never
    rewritten. That is what makes the whole styling pass free to re-run: with
    no comparison here it would delete and re-add every listed layer on every
    seed. Returns (paint, builder, fields, style, reasons); an empty `reasons`
    means do nothing. `style` holds top-level style_config keys, merged over
    the stored ones.
    """
    display = layer.get("display_name")
    builder_now = ((layer.get("style_config") or {}).get("builder")) or {}
    paint_now = layer.get("paint") or {}
    paint_delta: dict = {}
    builder_delta: dict = {}
    field_delta: dict = {}
    style_delta: dict = {}
    reasons: list[str] = []

    group = groups.get(display)
    if group and builder_now.get("folder_group_id") != group[0]:
        builder_delta = {
            "folder_group_id": group[0],
            "folder_group_name": group[1],
            "folder_group_expanded": True,
        }
        reasons.append("group")
    if display in pitch_aligned and paint_now.get("circle-pitch-alignment") != "map":
        paint_delta["circle-pitch-alignment"] = "map"
        reasons.append("pitch")

    # Repair a stored style that predates the service conversion, but only when
    # the dataset can actually support it. The layer response carries its
    # dataset's column_info, so this costs no extra request; an empty or absent
    # list fails the check and skips, which is the safe direction - never write
    # a style naming columns that cannot be confirmed to exist.
    fix = style_fixes.get(display, {})
    required = fix.get("requires_columns")
    if required:
        have = {
            c.get("name")
            for c in (layer.get("dataset_column_info") or [])
            if isinstance(c, dict)
        }
        if not set(required) <= have:
            fix = {}
    for key, value in (fix.get("paint") or {}).items():
        if paint_now.get(key) != value:
            paint_delta[key] = value
            reasons.append(f"paint.{key}")
    for key, value in (fix.get("fields") or {}).items():
        if layer.get(key) != value:
            field_delta[key] = value
            reasons.append(key)
    style_now = layer.get("style_config") or {}
    for key, value in (fix.get("style") or {}).items():
        if style_now.get(key) != value:
            style_delta[key] = value
            reasons.append(f"style.{key}")
    renamed = _renamed_scene_layer(display)
    if renamed and "display_name" not in field_delta:
        field_delta["display_name"] = renamed
        reasons.append("display_name")
    return paint_delta, builder_delta, field_delta, style_delta, reasons


def apply_showcase_styling(api: "Api") -> list[str]:
    """Legend titles, notes, folder groups, pitch-aligned circles and the
    exposure map's context layer - applied to whatever showcase maps exist.

    Idempotent throughout: every write is preceded by a read of the current
    value and skipped when it already matches, so a re-run costs GETs and
    changes nothing. Isolated per map, like the other post-builder passes: a
    flaky PUT does not stop the rest. Returns the maps it could not style; only
    a guarded update fails on them.

    Reads look for the SNAKE_CASE builder keys. The server canonicalizes
    style_config.builder on save, so folder_group_id is what comes back
    regardless of which spelling was written.
    """
    maps = api.list_maps()
    # Resolved once, and only if a map that needs it actually exists.
    live_quakes: bool | None = None
    unstyled: list[str] = []
    for name, map_id in sorted(maps.items()):
        # Every table that can carry work for a map has to be in this guard, or
        # that work silently never runs. MAP_LAYER_STYLE_FIXES reaches Restless
        # Earth today only because the same map happens to appear in two other
        # tables, which is luck rather than design: a fix added for a map listed
        # nowhere else would never have applied.
        if not any(
            name in table
            for table in (
                MAP_LEGEND_AND_NOTES,
                MAP_FOLDER_GROUPS,
                MAP_DESCRIPTIONS,
                MAP_LAYER_STYLE_FIXES,
                MAP_PITCH_ALIGNED_CIRCLES,
                MAP_VIEW_FIXES,
            )
        ):
            continue
        try:
            current = api.get_map(map_id)
            view_fix = MAP_VIEW_FIXES.get(name)
            if view_fix:
                wanted = view_fix["wanted"]
                present = {field: current.get(field) for field in wanted}
                if present in _view_baselines(view_fix):
                    api.set_view(map_id, **wanted)
                    print(f"  camera: {name}")
                elif present != wanted:
                    print(
                        f"  ! {name} camera differs from its expected baseline; "
                        "left unchanged",
                        file=sys.stderr,
                    )
            # Prose that asserts a live service waits for proof of one. The
            # legend title is not prose and makes no such claim, so it is never
            # held back.
            text_ok = True
            if name in MAP_TEXT_REQUIRES_LIVE_QUAKES:
                if live_quakes is None:
                    live_quakes = _quakes_are_live(api)
                text_ok = live_quakes

            delta = {}
            legend_spec = MAP_LEGEND_AND_NOTES.get(name)
            if legend_spec:
                legend_title, notes = legend_spec
                if current.get("legend_title") != legend_title:
                    delta["legend_title"] = legend_title
                if text_ok and current.get("notes") != notes:
                    delta["notes"] = notes
            # The description too, and for the same reason the notes are here:
            # it is written once at map creation, so a builder that skips an
            # existing map can never correct text that has gone false.
            description = MAP_DESCRIPTIONS.get(name)
            if (
                text_ok
                and description is not None
                and current.get("description") != description
            ):
                delta["description"] = description
            if not text_ok:
                print(
                    f"  (holding the live-service wording on {name!r}: the quake "
                    "datasets do not read from the service yet)"
                )
            if delta:
                api.set_view(map_id, **delta)
                print(f"  {'/'.join(sorted(delta))}: {name}")

            layers = current.get("layers") or []
            if name == EXPOSURE_MAP and _ensure_basin_context_layer(
                api, map_id, layers
            ):
                layers = (api.get_map(map_id) or {}).get("layers") or []

            groups = MAP_FOLDER_GROUPS.get(name, {})
            pitch_aligned = MAP_PITCH_ALIGNED_CIRCLES.get(name, ())
            style_fixes = MAP_LAYER_STYLE_FIXES.get(name, {})
            for layer in layers:
                (
                    paint_delta,
                    builder_delta,
                    field_delta,
                    style_delta,
                    reasons,
                ) = _layer_style_delta(layer, groups, pitch_aligned, style_fixes)
                if reasons:
                    _restyle_layer(
                        api,
                        map_id,
                        layer,
                        paint=paint_delta,
                        builder=builder_delta,
                        fields=field_delta,
                        style=style_delta,
                    )
                    print(
                        f"  {'+'.join(reasons)}: {name} / {layer.get('display_name')}"
                    )
        except (httpx.HTTPStatusError, httpx.TimeoutException) as e:
            print(f"  WARNING: could not style {name!r}: {e}", file=sys.stderr)
            unstyled.append(name)
    return unstyled


def apply_globe_projection(api: "Api") -> list[str]:
    """Put the global showcase maps on the globe projection (GLOBE_PROJECTION_MAPS).

    Runs over the maps that EXIST rather than inside each builder, because a
    builder skips a map it already found - so setting the projection at
    creation time would reach a fresh instance and never an existing one.

    Idempotent, and careful about what it writes: basemap_config is NOT merged
    server-side. PUT dumps the whole submodel, so a bare {"projection": ...}
    body silently resets every other basemap setting to its default. The stored
    config is read first and sent back with one key changed, and a map already
    on the globe is left alone entirely.

    Best-effort like enrich_showcase_metadata: a flaky PUT must not fail a seed
    whose maps and data are already built.
    """
    maps = api.list_maps()
    missed: list[str] = []
    for name in GLOBE_PROJECTION_MAPS:
        map_id = maps.get(name)
        if not map_id:
            continue
        try:
            config = dict(api.get_map(map_id).get("basemap_config") or {})
            if config.get("projection") == "globe":
                print(f"  [ok] already on the globe: {name}")
                continue
            config["projection"] = "globe"
            api.set_view(map_id, basemap_config=config)
            print(f"  globe projection: {name}")
        except (httpx.HTTPStatusError, httpx.TimeoutException) as e:
            print(
                f"  WARNING: could not set globe projection on {name!r}: {e}",
                file=sys.stderr,
            )
            missed.append(name)
    return missed


def run_maintenance_mode(api: Api, args) -> int | None:
    """Run whichever terminal maintenance flag was passed, if any.

    Returns an exit code when one ran, or None to fall through to a normal
    seed. Each of these is a MODE rather than a step: it does its one job
    against an already-seeded instance and exits, so none of them compose with
    each other or with --only.
    """
    if args.refresh_quakes:
        return refresh_quakes(api)
    if args.refresh_services:
        if cambridge is None:
            # The quake binding still refreshes, but the run reports the
            # bindings it could not reach.
            print(_CAMBRIDGE_UNAVAILABLE + "; refreshing the quake binding only", file=sys.stderr)
            refresh_quakes(api)
            return 1
        return cambridge.refresh_services(
            types.SimpleNamespace(
                **{name: globals()[name] for name in cambridge.SEEDER_HELPERS}
            ),
            api,
            (QUAKES_TITLE, QUAKES_TITLE_LEGACY, QUAKES_HEAT_LEGACY_TITLE),
        )
    if args.refresh_hurdat2:
        return refresh_hurdat2(api)
    if args.prune_userdata:
        return prune_userdata(api, execute=args.execute)
    if args.story_and_dashboard:
        return run_story_and_dashboard(api)
    return None


def _builder_outcome_line(bname: str, result: str | None) -> str | None:
    """What main() prints for a builder that produced no NEW map, or None.

    None means "this result is a map id, record it as built". Split out of
    main() so the wording is testable and so the pinned case cannot drift back
    to the generic line, which tells the operator to do the one thing that
    would break the examples: "use --force to recreate" is exactly what --force
    declines to do to a pinned map.

    A falsy result keeps the generic line it has always had - a builder that
    returned nothing built nothing.
    """
    if result == "(pinned)":
        return (
            f"  {bname}: kept as-is - externally pinned (PINNED_MAP_NAMES), so "
            "--force left its id and share links alone; --force-pinned builds "
            "a fresh row beside it"
        )
    if result and result.startswith("(missing: "):
        return f"  {bname}: skipped, not built yet: {result[10:-1]}"
    if not result or result == "(skipped)":
        return f"  {bname}: already exists, skipped (use --force to recreate)"
    return None


def _backfill_thumbnails(base_url: str, username: str, password: str) -> None:
    """Open every thumbnail-less map in a real browser (see
    backfill-map-thumbnails.mjs) so the gallery stops showing grey
    placeholders. Best-effort: a missing `node` or an unconfigured Playwright
    browser must not turn a good seed into a failed one.
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backfill-map-thumbnails.mjs")
    # Spell out the env the manual command needs: base_url/username may differ
    # from the mjs script's own defaults (admin, localhost:8080), and the
    # password is never echoed - a real value here would land in shell history.
    manual_cmd = (
        f"GEOLENS_URL={base_url} GEOLENS_ADMIN_USERNAME={username} "
        f"GEOLENS_ADMIN_PASSWORD=<your password> node {script} --include-public"
    )
    env = dict(os.environ)
    env["GEOLENS_URL"] = base_url
    env["GEOLENS_ADMIN_USERNAME"] = username
    env["GEOLENS_ADMIN_PASSWORD"] = password
    print("\nBackfilling map thumbnails...")
    sys.stdout.flush()  # the child inherits stdout and writes unbuffered; keep log order sane
    try:
        result = subprocess.run(["node", script, "--include-public"], env=env)
    except FileNotFoundError:
        print(f"  node not found; run the backfill manually: {manual_cmd}")
        return
    if result.returncode != 0:
        print(
            f"  thumbnail backfill exited {result.returncode}; "
            f"run it manually once fixed: {manual_cmd}"
        )


EMBEDDINGS_POLL_ATTEMPTS = 10
EMBEDDINGS_POLL_INTERVAL = 5


def _semantic_setting_source(api: Api) -> str | None:
    r = api.client.get(f"{api.base}/api/settings/all/", headers=api.h)
    r.raise_for_status()
    return next(
        (
            item["source"]
            for item in r.json()["tabs"].get("ai", [])
            if item["key"] == "semantic_search_enabled"
        ),
        None,
    )


def _run_embedding_backfill(api: Api) -> dict | None:
    """Queue the backfill and return its finished job; None when one is already running."""
    r = api.client.post(f"{api.base}/api/admin/backfill-embeddings/", headers=api.h)
    if r.status_code == 409:
        return None
    r.raise_for_status()
    return api.poll(r.json()["job_id"], timeout=1800)


def enable_semantic_search(api: Api) -> None:
    """Embed the catalog and turn semantic search on when the deployment can
    generate embeddings and nobody has chosen a value for the setting.

    Embeddings need the OpenAI-compatible key, which is separate from the chat
    provider's, so readiness comes from /settings/api-key-status/ and the AI
    switch rather than ai-status `configured`. No key is read. The backfill
    runs first and the setting is flipped only after it succeeds, so a failed
    run leaves the next seed to retry. A value an admin or the environment
    already set is left alone.
    """
    status = api.client.get(f"{api.base}/api/admin/ai-status/", headers=api.h)
    status.raise_for_status()
    ai = status.json()
    keys = api.client.get(f"{api.base}/api/settings/api-key-status/", headers=api.h)
    keys.raise_for_status()
    if not ai.get("enabled") or not keys.json().get("openai_configured"):
        print(
            "  Semantic search stays off: it needs AI enabled and an "
            "OpenAI-compatible embedding key (OPENAI_API_KEY; Anthropic has no "
            "embedding API). Set them, then enable Semantic Search and run the "
            "embedding backfill."
        )
        return
    if ai.get("semantic_search_enabled"):
        # Only records without embeddings are embedded, so a complete catalog is
        # zero work and an earlier partial run gets its failures retried.
        enable = False
    else:
        source = _semantic_setting_source(api)
        if source != "default":
            print(f"  Semantic search is off by choice (source: {source}); leaving it alone.")
            return
        enable = True
    print("  Generating embeddings for semantic search...")
    job = _run_embedding_backfill(api)
    if job is None:
        print("  An embedding backfill is already running; rerun the seed once it finishes.")
        return
    # A run that embedded only some rows still finishes as complete.
    if job.get("rows_failed"):
        print(
            f"  {job['rows_failed']} record(s) failed to embed; semantic search "
            "not enabled. Rerun the seed to retry."
        )
        return
    # ai-status caches has_embeddings for 30 s, so a fast run can still read False.
    for attempt in range(EMBEDDINGS_POLL_ATTEMPTS):
        if attempt:
            time.sleep(EMBEDDINGS_POLL_INTERVAL)
        after = api.client.get(f"{api.base}/api/admin/ai-status/", headers=api.h)
        after.raise_for_status()
        if after.json().get("has_embeddings"):
            break
    else:
        # A run whose embedding config did not resolve completes having done nothing.
        print(
            "  The backfill produced no embeddings; semantic search not enabled. "
            "Check the embedding model settings."
        )
        return
    if enable:
        # The backfill can take a while; an admin may have chosen a value since.
        if _semantic_setting_source(api) != "default":
            print("  Semantic search was set while embeddings ran; leaving it alone.")
            return
        put = api.client.put(
            f"{api.base}/api/settings/",
            headers=api.h,
            json={"settings": {"semantic_search_enabled": True}},
        )
        put.raise_for_status()
    print("  Embeddings generated; semantic search is on.")


def _print_pinned_summary(base_url: str, username: str, password: str) -> None:
    """Print each pinned map/dataset's current id, for the geolens-examples
    handoff. Best-effort: logs in fresh and never fails the seed.
    """
    try:
        api = Api.login(base_url, username, password)
        print("\nPinned ids (for geolens-examples):")
        maps_by_name = api.list_maps()
        for name in PINNED_MAP_NAMES:
            map_id = maps_by_name.get(name)
            if map_id is None:
                print(f"  ! map {name!r} not found this run")
                continue
            print(f"  map     {name}: {map_id}")

        try:
            stories_by_title = api.list_stories()
        except httpx.HTTPError as e:
            print(f"  ! stories not listed: {e}")
        else:
            for title in PINNED_STORY_TITLES:
                story_id = stories_by_title.get(title)
                if story_id is None:
                    print(f"  ! story {title!r} not found this run")
                    continue
                print(f"  story   {title}: {story_id}")

        embedded_id = maps_by_name.get(PINNED_MAP_EMBEDDED_BY_TOKEN)
        if embedded_id is not None and api.map_share_token(embedded_id) is None:
            print(
                f"  !! {PINNED_MAP_EMBEDDED_BY_TOKEN!r} has no active share link "
                "- mint one from the Share dialog"
            )

        datasets_by_title = api.datasets_by_title()
        for title in PINNED_DATASET_TITLES:
            dataset_id = datasets_by_title.get(title)
            if dataset_id is None:
                print(f"  ! dataset {title!r} not found this run")
                continue
            print(f"  dataset {title}: {dataset_id}")

        print(
            "\nAfter reseeding the public demo, notify geolens-examples from a "
            "machine with GitHub credentials:\n"
            "  gh api repos/geolens-io/geolens-examples/dispatches "
            "-f event_type=demo-reseeded"
        )
    except httpx.HTTPError as e:
        print(f"\nSkipped the pinned-ids summary: {e}")


def _rerun_command(argv: list[str], bname: str) -> str:
    """The original command line narrowed to one builder, without the password.

    argparse accepts any unambiguous prefix of a long option, so `--pass x` and
    `--passw=x` are the password flag too.
    """

    def is_flag(arg: str, option: str) -> bool:
        name = arg.split("=", 1)[0]
        return len(name) > 2 and option.startswith(name)

    kept: list[str] = []
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
        elif is_flag(arg, "--only") or is_flag(arg, "--password"):
            skip_value = "=" not in arg
        else:
            kept.append(arg)
    return shlex.join(["python3", "scripts/seed-showcase.py", *kept, "--only", bname])


def main() -> int:
    ap = argparse.ArgumentParser(description="Seed GeoLens showcase maps.")
    ap.add_argument(
        "--base-url",
        default=os.environ.get(
            "GEOLENS_BASE_URL",
            os.environ.get("GEOLENS_URL", DEFAULT_BASE_URL),
        ),
    )
    ap.add_argument(
        "--username", default=os.environ.get("GEOLENS_ADMIN_USERNAME", "admin")
    )
    ap.add_argument("--password", default=os.environ.get("GEOLENS_ADMIN_PASSWORD"))
    ap.add_argument(
        "--no-terrain",
        action="store_true",
        help="skip the Matterhorn terrain hero (fastest seed; ~62 COG downloads)",
    )
    ap.add_argument(
        "--no-sentinel2",
        action="store_true",
        help="skip the Sentinel-2 by-reference map (needs Titiler->S3 egress "
        "at view time)",
    )
    ap.add_argument(
        "--no-oceans",
        action="store_true",
        help="skip the ETOPO 2022 relief layer (saves a ~466 MB worker download)",
    )
    ap.add_argument(
        "--canopy-geojson",
        help="prepared East Village canopy sample from prepare-showcase-canopy.sh",
    )
    ap.add_argument("--copc-file", help="pinned Autzen Stadium COPC file")
    ap.add_argument("--tiles3d-archive", help="pinned Amsterdam 3DBAG archive")
    ap.add_argument("--matterhorn-routes-geojson", help="pinned OSM routes if Overpass is unavailable")
    ap.add_argument("--matterhorn-peaks-geojson", help="pinned OSM peaks if Overpass is unavailable")
    ap.add_argument(
        "--expected-state",
        help="protected showcase snapshot to verify before changing existing content",
    )
    ap.add_argument(
        "--showcase-121",
        action="store_true",
        help="include the new canopy and external-client samples in a full seed",
    )
    ap.add_argument(
        "--only",
        choices=[
            "catalog",
            "restless",
            "manhattan",
            "city-shade",
            "copc",
            "tiles3d",
            "hurricanes",
            "hurricane-exposure",
            "meteorites",
            "matterhorn",
            "sentinel2",
            "collections",
            "embed",
            "story",
            "dashboard",
            "skyline-dashboard",
            "skyline-story",
            "nyc-story",
            "cambridge-catalog",
            "cambridge-trees",
            "cambridge-parcels",
            "cambridge-tree-dashboard",
            "cambridge-land-dashboard",
            "cambridge-story",
        ],
        help="build only one showcase item",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="re-create showcase maps/datasets even if they already exist "
        "(the externally pinned maps are kept - see --force-pinned). The "
        "Cambridge section is never rebuilt by --force: delete its parcels "
        "upload, derived datasets or imported map first to rebuild them",
    )
    ap.add_argument(
        "--force-pinned",
        action="store_true",
        help="with --force, stop keeping the externally pinned maps "
        "(PINNED_MAP_NAMES). What that costs is NOT the same for all four. For "
        "'New York From Orbit' (Sentinel-2) it deletes the existing row(s) and "
        "their share links first and then recreates, so the externally "
        "referenced UUID is destroyed. For the other three the builder creates "
        "a fresh row beside the existing one, which keeps its UUID and share "
        "links until you delete it by hand. Either way, move the "
        "geolens-examples references (ci/fixtures.json, index.html) onto the "
        "new ids",
    )
    ap.add_argument(
        "--prune",
        action="store_true",
        help="first delete the retired first-generation showcase maps/datasets",
    )
    ap.add_argument(
        "--refresh-quakes",
        action="store_true",
        help="re-pull the earthquake data from its USGS service binding, "
        "then exit (the demo's weekly cron - nothing refreshes on its own)",
    )
    ap.add_argument(
        "--refresh-services",
        action="store_true",
        help="re-pull every service-bound showcase dataset (the earthquakes and "
        "the Cambridge layers), then exit; exits non-zero if any fails",
    )
    ap.add_argument(
        "--refresh-hurdat2",
        action="store_true",
        help="re-fetch HURDAT2 into both track datasets and rebuild the derived "
        "exposure chain, then exit (run after NHC publishes a new season)",
    )
    ap.add_argument(
        "--prune-userdata",
        action="store_true",
        help="report visitor-uploaded maps/datasets a cleanup would delete, then "
        "exit. DRY RUN unless --execute is also passed",
    )
    ap.add_argument(
        "--story-and-dashboard",
        action="store_true",
        help="use existing source maps and datasets to set attribute titles and "
        "value labels, update the earthquake and skyline dashboards, and publish "
        "the hurricane and skyline stories. Also publish New York, From Orbit to "
        "the Street Tree if all its inputs are available, then exit. This can "
        "overwrite drafts and dashboard settings and make stories and dashboard "
        "maps public",
    )
    ap.add_argument(
        "--execute",
        action="store_true",
        help="with --prune-userdata, actually perform the deletions",
    )
    ap.add_argument(
        "--no-semantic",
        action="store_true",
        help="skip enabling semantic search and the embedding backfill when an "
        "AI provider is configured",
    )
    ap.add_argument(
        "--no-thumbnails",
        action="store_true",
        help="skip the automatic post-seed thumbnail backfill",
    )
    args = ap.parse_args()
    if not args.password:
        ap.error("--password or GEOLENS_ADMIN_PASSWORD is required")
    if args.execute and not args.prune_userdata:
        # --execute is a modifier, not a mode. Silently ignoring a stray one
        # would be fine today and a trap the moment anything else grows a
        # dry-run pair.
        ap.error("--execute is only meaningful with --prune-userdata")
    if args.force_pinned and not args.force:
        # Same shape as --execute: a modifier, not a mode. On its own it reads
        # like "force the pinned maps" and would do nothing whatsoever.
        ap.error("--force-pinned is only meaningful with --force")
    if args.expected_state and (
        args.force
        or args.prune
        or args.prune_userdata
        or args.refresh_quakes
        or args.refresh_services
        or args.refresh_hurdat2
        or args.story_and_dashboard
        or args.only
        in (
            "embed",
            "story",
            "dashboard",
            "skyline-dashboard",
            "skyline-story",
            "nyc-story",
            "cambridge-catalog",
            "cambridge-trees",
            "cambridge-parcels",
            "cambridge-tree-dashboard",
            "cambridge-land-dashboard",
            "cambridge-story",
        )
    ):
        ap.error(
            "--expected-state cannot be combined with force, prune, refresh, "
            "story, dashboard or embed runs"
        )

    print(f"Logging in to {args.base_url} as {args.username}...")
    api = Api.login(args.base_url, args.username, args.password)
    if args.expected_state:
        state_path = Path(__file__).with_name("showcase-121-state.py")
        state_spec = importlib.util.spec_from_file_location("showcase_121_state", state_path)
        state_module = importlib.util.module_from_spec(state_spec)
        state_spec.loader.exec_module(state_module)
        with open(args.expected_state, encoding="utf-8") as stream:
            expected = json.load(stream)
        # The admin dataset list is cached for up to 60 s, so a retry right
        # after an interrupted run could miss a row that run committed and
        # import it twice.
        print("  waiting 61 s for the cached admin dataset list to expire...")
        time.sleep(61)
        if state_module.snapshot(api) != expected:
            raise RuntimeError("showcase state changed since the protected snapshot")
        problems = state_module.unrestorable_changes(api)
        problems += view_baseline_problems(api)
        if problems:
            raise RuntimeError(
                "the guarded update would stop partway or change what restore "
                "cannot undo: "
                + "; ".join(problems)
            )

    # Before the maintenance modes that look maps up by their current names.
    # Prune stays read-only until --execute and recognises old names, and the
    # scheduled refreshes never read a map.
    if not (args.prune_userdata or args.refresh_quakes or args.refresh_services):
        rename_legacy_maps(api)
    maintenance = run_maintenance_mode(api, args)
    if maintenance is not None:
        return maintenance

    if args.prune:
        prune(api)

    def cambridge_builder(name):
        if cambridge is None:
            return lambda a, force=False, force_pinned=False: _CAMBRIDGE_UNAVAILABLE
        cam = types.SimpleNamespace(
            **{n: globals()[n] for n in cambridge.SEEDER_HELPERS}
        )
        return lambda a, force=False, force_pinned=False: getattr(cambridge, name)(
            cam, a, force=force, force_pinned=force_pinned
        )

    fns = {
        "catalog": build_catalog,
        "restless": lambda a, force=False, force_pinned=False: build_restless_earth(
            a, force=force, with_oceans=not args.no_oceans, force_pinned=force_pinned
        ),
        "manhattan": build_manhattan,
        "city-shade": lambda a, force=False, force_pinned=False: build_city_in_shade(
            a,
            canopy_geojson=args.canopy_geojson,
            force=force,
            force_pinned=force_pinned,
        ),
        "copc": lambda a, force=False, force_pinned=False: build_client_sample(
            a,
            args.copc_file,
            COPC_TITLE,
            COPC_SHA256,
            "pointcloud",
            SHOWCASE_METADATA[COPC_TITLE]["summary"],
        ),
        "tiles3d": lambda a, force=False, force_pinned=False: build_client_sample(
            a,
            args.tiles3d_archive,
            TILES3D_TITLE,
            TILES3D_SHA256,
            "tiles3d",
            SHOWCASE_METADATA[TILES3D_TITLE]["summary"],
        ),
        "hurricanes": build_hurricanes,
        "hurricane-exposure": build_hurricane_exposure,
        "meteorites": build_meteorites,
        "matterhorn": lambda a, force=False, force_pinned=False: build_matterhorn(
            a, force=force, force_pinned=force_pinned,
            routes_geojson=args.matterhorn_routes_geojson,
            peaks_geojson=args.matterhorn_peaks_geojson,
        ),
        "sentinel2": build_sentinel2,
        "collections": build_collections,
        "embed": build_embed_demo,
        "story": seed_hurricane_story,
        "dashboard": seed_quake_dashboard,
        "skyline-dashboard": seed_skyline_dashboard,
        "skyline-story": seed_skyline_story,
        "nyc-story": seed_nyc_story,
        "cambridge-catalog": cambridge_builder("build_catalog"),
        "cambridge-trees": cambridge_builder("build_trees_map"),
        "cambridge-parcels": cambridge_builder("build_parcels_map"),
        "cambridge-tree-dashboard": cambridge_builder("seed_tree_dashboard"),
        "cambridge-land-dashboard": cambridge_builder("seed_land_dashboard"),
        "cambridge-story": cambridge_builder("seed_cambridge_story"),
    }

    built = {}
    failed = {}
    if args.only:
        builders = [(args.only, fns[args.only])]
    else:
        builders = [
            ("catalog", fns["catalog"]),
            ("restless", fns["restless"]),
            ("manhattan", fns["manhattan"]),
            ("hurricanes", fns["hurricanes"]),
            ("hurricane-exposure", fns["hurricane-exposure"]),
            ("meteorites", fns["meteorites"]),
        ]
        if not args.no_terrain:
            builders.append(("matterhorn", fns["matterhorn"]))
        if not args.no_sentinel2:
            builders.append(("sentinel2", fns["sentinel2"]))
        if args.showcase_121:
            builders.extend(
                [
                    ("city-shade", fns["city-shade"]),
                    ("copc", fns["copc"]),
                    ("tiles3d", fns["tiles3d"]),
                ]
            )
        # A guarded update skips the city section: its maps and dashboards are
        # new content outside the snapshot.
        if not args.expected_state:
            builders.extend(
                (name, fns[name])
                for name in (
                    "cambridge-catalog",
                    "cambridge-trees",
                    "cambridge-parcels",
                    "cambridge-tree-dashboard",
                    "cambridge-land-dashboard",
                )
            )
        # The stories read the hurricane and Manhattan maps, the dashboards the
        # quake and building layers.
        # A guarded update skips both: a new story and map are outside the
        # snapshot, so a rollback could not withdraw them.
        if not args.expected_state:
            builders.extend(
                [
                    ("story", fns["story"]),
                    ("dashboard", fns["dashboard"]),
                    ("skyline-dashboard", fns["skyline-dashboard"]),
                    ("skyline-story", fns["skyline-story"]),
                    ("nyc-story", seed_nyc_story_if_ready),
                    ("cambridge-story", fns["cambridge-story"]),
                ]
            )
        # collections + embed LAST: they reference the datasets above.
        builders.append(("collections", fns["collections"]))
        # A guarded update skips it: a new embed map and token are outside the
        # snapshot, so a rollback could not withdraw them.
        if not args.expected_state:
            builders.append(("embed", fns["embed"]))
    for bname, fn in builders:
        # One flaky upstream must not kill the whole seed (e.g. the NYC
        # buildings table mid-replace): isolate each builder, report at end.
        # httpx.TimeoutException is NOT builtins.TimeoutError - catch both.
        try:
            # Every builder takes the same (api, force, force_pinned) so the
            # pinned-map rule cannot be forgotten by a builder added later; the
            # two with no map of their own ignore force_pinned.
            result = fn(api, force=args.force, force_pinned=args.force_pinned)
        except (httpx.HTTPError, RuntimeError, TimeoutError) as e:
            print(f"\nERROR in [{bname}]: {e}", file=sys.stderr)
            if isinstance(e, httpx.HTTPStatusError):
                print(e.response.text[:500], file=sys.stderr)
            failed[bname] = str(e)
            continue
        outcome = _builder_outcome_line(bname, result)
        if outcome is None:
            built[bname] = result
        else:
            print(outcome)

    _repair_quake_layers_step(api, args, failed)

    if not args.expected_state:
        try:
            set_attribute_titles(api)
        except httpx.HTTPError as e:
            print(f"\nERROR in [attribute titles]: {e}", file=sys.stderr)
            failed["attribute titles"] = str(e)

    # Backfill license + keywords on whatever showcase datasets now exist (the
    # ingest flow leaves them "proprietary" with no keywords). Isolated per
    # dataset; a guarded update fails on any it could not write.
    print("\nEnriching catalog metadata (license + keywords)...")
    unenriched = enrich_showcase_metadata(api, include_cambridge=not args.expected_state)
    if unenriched and args.expected_state:
        failed["metadata"] = ", ".join(unenriched)

    # Same shape and the same reason: applied to whatever showcase maps exist,
    # so an instance seeded before this landed gets the globe too.
    print("\nApplying the globe projection to the global showcase maps...")
    unprojected = apply_globe_projection(api)
    if unprojected and args.expected_state:
        failed["globe projection"] = ", ".join(unprojected)

    print("\nApplying showcase styling (legends, groups, context layer)...")
    unstyled = apply_showcase_styling(api)
    if unstyled and args.expected_state:
        failed["styling"] = ", ".join(unstyled)

    # The scenes are imported by reference, so a refresh is what proves it:
    # skipped when --no-sentinel2 meant none were built, when --only built
    # something else entirely, and in a guarded update, whose snapshot cannot
    # restore a moved asset pointer.
    if (
        not args.no_sentinel2
        and args.only in (None, "sentinel2")
        and not args.expected_state
    ):
        refresh_sentinel2_scenes(api)

    print("\nDone. Showcase:")
    for bname, mid in built.items():
        if bname in ("catalog", "cambridge-catalog"):
            continue
        path = (
            "collections"
            if bname == "collections"
            else "api/stories"
            if bname in ("story", "skyline-story", "nyc-story", "cambridge-story")
            else "datasets"
            if bname in ("copc", "tiles3d")
            else "maps"
        )
        print(f"  {bname:12s} {args.base_url}/{path}/{mid}")
    if not args.only:
        skipped = []
        if args.no_terrain:
            skipped.append("--no-terrain (Matterhorn)")
        if args.no_sentinel2:
            skipped.append("--no-sentinel2 (Sentinel-2)")
        if args.no_oceans:
            skipped.append("--no-oceans (ETOPO relief layer)")
        if skipped:
            print(
                f"\n(Skipped: {', '.join(skipped)} - re-run without the flag to add.)"
            )
    if failed:
        print("\nFAILED builders (re-run each with --only when resolved):")
        for bname, msg in failed.items():
            print(f"  {bname}: {msg[:200]}", file=sys.stderr)
        for bname in failed:
            if bname in fns:
                print(f"  rerun: {_rerun_command(sys.argv[1:], bname)}", file=sys.stderr)
        return 1

    if not args.no_semantic and not args.expected_state:
        print("\nChecking semantic search...")
        try:
            enable_semantic_search(api)
        except (httpx.HTTPError, RuntimeError, TimeoutError) as e:
            print(f"  WARNING: semantic search step failed: {e}", file=sys.stderr)

    if not args.no_thumbnails:
        _backfill_thumbnails(args.base_url, args.username, args.password)
    _print_pinned_summary(args.base_url, args.username, args.password)
    return 0


if __name__ == "__main__":
    sys.exit(main())
