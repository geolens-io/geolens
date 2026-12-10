"""The suite never points the app's default engine at the dev database."""

import os
import subprocess
import sys
from pathlib import Path

from app.core.config import settings
from app.core.db.session import engine

_BACKEND = Path(__file__).resolve().parents[1]


def test_this_run_uses_the_maintenance_database():
    assert settings.postgres_db == "postgres"
    assert engine.url.database == "postgres"


def test_the_pin_beats_a_dev_database_and_url_overrides_in_the_environment():
    probe = (
        "import tests\n"
        "from app.core.config import settings\n"
        "from app.core.db.session import engine\n"
        "print('DB', settings.postgres_db, engine.url.database,"
        " bool(settings.database_url_override),"
        " bool(settings.tile_database_url_override))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=_BACKEND,
        env={
            **os.environ,
            "POSTGRES_DB": "geolens",
            "DATABASE_URL_OVERRIDE": "postgresql+asyncpg://dev@127.0.0.1:1/geolens",
            "TILE_DATABASE_URL_OVERRIDE": "postgresql+asyncpg://dev@127.0.0.1:1/geolens",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("DB ")]
    assert lines == ["DB postgres postgres False False"]
