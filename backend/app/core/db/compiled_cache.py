"""Keep statements whose shape a caller chooses out of the statement caches.

SQLAlchemy keeps the compiled form of each distinct statement, up to several
hundred per engine, and its asyncpg dialect keeps a hundred or more prepared on
each connection, in PostgreSQL's memory. Both pay for statements the app repeats.
A filter a caller wrote gives its statement a shape of its own, which would stay
in both, at megabytes for a long one, and rarely be used again.
"""

from typing import Any, Final

from sqlalchemy import Connection, Engine, event
from sqlalchemy.engine.interfaces import CacheStats
from sqlalchemy.sql.elements import Grouping

# For a text() statement: ``session.execute(stmt, execution_options=UNCACHED)``.
# SQLAlchemy refuses this option on the statement itself.
UNCACHED: Final[dict[str, Any]] = {"compiled_cache": None}


class UncachedClause(Grouping):
    """A clause that keeps any statement holding it out of the compiled cache.

    It works at any depth, where an execution option would have to follow the
    statement through each subquery it becomes part of.
    """

    inherit_cache = False


@event.listens_for(Engine, "before_cursor_execute")
def _prepare_uncached_statements_once(
    conn: Connection, cursor, statement, parameters, context, executemany
) -> None:
    """Keep a statement prepared only if its compiled form is kept too.

    The dialect has no setting for one statement, so this takes its cache away
    for those, and gives it back before the next.
    """
    driver = conn.connection.dbapi_connection
    if not hasattr(driver, "_prepared_statement_cache"):
        return
    kept = conn.info.setdefault("prepared_statements", driver._prepared_statement_cache)
    once = context is not None and context.cache_hit in (
        CacheStats.CACHING_DISABLED,
        CacheStats.NO_CACHE_KEY,
    )
    driver._prepared_statement_cache = None if once else kept
