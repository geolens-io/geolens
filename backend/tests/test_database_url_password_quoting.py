"""The database URLs built from POSTGRES_* settings, and the test migration
config given one, carry any password and user name intact."""

from __future__ import annotations

import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from app.core.config import settings
from tests.conftest import _alembic_config_for

_PASSWORD = "p@ss%41:/w?rd#x"
_USER = "geo@lens:x"


@pytest.mark.parametrize(
    ("prop", "database"),
    [
        ("database_url", "postgres_db"),
        ("database_url_sync", "postgres_db"),
        ("test_database_url", "postgres_db_test"),
        ("test_database_url_sync", "postgres_db_test"),
    ],
)
def test_a_url_round_trips_the_password(prop: str, database: str):
    configured = settings.model_copy(
        update={
            "postgres_user": _USER,
            "postgres_password": SecretStr(_PASSWORD),
            "database_url_override": None,
        }
    )

    url = make_url(getattr(configured, prop))

    assert url.password == _PASSWORD
    assert url.username == _USER
    assert url.host == configured.postgres_host
    assert url.port == configured.postgres_port
    assert url.database == getattr(configured, database)


def test_the_test_migration_config_keeps_an_encoded_url():
    configured = settings.model_copy(
        update={
            "postgres_password": SecretStr("p+ss!&x%"),
            "database_url_override": None,
        }
    )

    config = _alembic_config_for(configured.test_database_url)

    stored = config.get_main_option("sqlalchemy.url")
    assert stored == configured.test_database_url
    assert make_url(stored).password == "p+ss!&x%"
