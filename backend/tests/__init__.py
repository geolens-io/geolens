import os

# Every way of running the suite (host, `make test`, CLI round trip, an old
# .env.test) points POSTGRES_DB at the empty `postgres` maintenance database.
# conftest creates and migrates a per-session test database through it, and a
# test that reaches the app's default engine instead fails with "relation does
# not exist" rather than writing to the dev database. This runs before
# tests/conftest.py imports app.core.config, which builds `settings` and the
# shared engine at import.
os.environ["POSTGRES_DB"] = "postgres"
# A URL override would still win over POSTGRES_DB; blank reads as unset.
os.environ["DATABASE_URL_OVERRIDE"] = ""
os.environ["TILE_DATABASE_URL_OVERRIDE"] = ""
