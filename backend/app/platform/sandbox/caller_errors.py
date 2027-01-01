"""What was wrong with a caller's own SQL, said without PostgreSQL's words.

PostgreSQL's message, hint and detail can name tables, columns and schemas the
caller may not read, so none of that text is used. The SQLSTATE picks a fixed
sentence, and the error's position picks the name, copied from the statement
the caller wrote.
"""

from __future__ import annotations

import re
from typing import NoReturn

from sqlalchemy.exc import DBAPIError

from app.core.db.sqlstate import TABLE_ABSENT, sqlstate
from app.platform.sandbox.schemas import SandboxError

_IDENTIFIER = r'(?:[^\W\d][\w$]*|"(?:[^"\x00-\x1f]|"")+")'
_NAME_RE = re.compile(
    rf"(?P<name>{_IDENTIFIER}(?:\s*\.\s*{_IDENTIFIER})*)(?P<star>\s*\.\s*\*)?"
)
# PostgreSQL's 63-byte identifier limit, plus the quotes.
_MAX_NAME_CHARS = 65

# SQLSTATE -> (sentence with the caller's name, sentence without it).
# 42501 (insufficient_privilege) and 3F000 (invalid_schema_name) are left out:
# answering them differently from each other would tell a hidden schema from one
# that doesn't exist.
_NAMED_MISTAKES = {
    "42703": (
        "Column {name} does not exist",
        "Query uses a column that does not exist",
    ),
    "42702": (
        "Column {name} is ambiguous; add its table name or alias",
        "Query uses an ambiguous column; add its table name or alias",
    ),
    "42704": (
        "Type or window {name} does not exist",
        "Query uses a type or window that does not exist",
    ),
    "42883": (
        "Function or operator {name} does not exist for these argument types",
        "Query uses a function or operator that does not exist for these "
        "argument types",
    ),
}
_FIXED_MISTAKES = {
    "21000": "A subquery used as a value returned more than one row",
    "42601": "Invalid SQL syntax",
    "42712": "Query uses the same table name or alias more than once",
    "42725": "Query calls a function whose argument types are ambiguous; add casts",
    "42803": (
        "Query mixes grouped and ungrouped columns, or uses an aggregate where "
        "one is not allowed"
    ),
    "42804": "Query uses a value of the wrong type",
    "42809": "Query uses a function in a way it does not support",
    "42846": "Query uses a cast between types that cannot be converted",
    "42P10": "ORDER BY or DISTINCT refers to a column that is not selected",
    "42P18": "Query uses a value whose type cannot be determined; add a cast",
    "42P20": "Query uses a window function where one is not allowed",
}


def raise_if_caller_mistake(exc: Exception, sql: str, written: str) -> None:
    """Raise the ``SandboxError`` for a mistake in caller-written SQL, if it is one.

    ``sql`` is the statement as it ran and ``written`` as the caller sent it.
    They differ where a tenant's physical schema replaced ``data``; a name that
    isn't in ``written`` is never repeated.
    """
    if not isinstance(exc, DBAPIError) or sql not in (exc.statement or ""):
        return
    code = sqlstate(exc) or ""
    offset = _offset_in(exc, sql)
    if code in _NAMED_MISTAKES:
        named, unnamed = _NAMED_MISTAKES[code]
        name = _name_at(sql, offset, written)
        _raise_caller_error(named.format(name=name) if name else unnamed, exc)
    if code in _FIXED_MISTAKES:
        _raise_caller_error(_FIXED_MISTAKES[code], exc)
    if code in TABLE_ABSENT:
        # One state for two faults: a relation that is gone, and a column
        # qualified by a name FROM doesn't have. Only PostgreSQL can tell them
        # apart, by the function that raised the error.
        if _raised_by(exc) != "errorMissingRTE":
            raise SandboxError("table_not_accessible", "Table not accessible") from exc
        name = _name_at(sql, offset, written, qualifier=True)
        _raise_caller_error(
            f"{f'Table or alias {name}' if name else 'A table or alias'} is not in "
            "the FROM clause; use a table's alias if it has one",
            exc,
        )
    if code.startswith("22"):
        # Not every data exception reaches SQLAlchemy as a DataError: a division
        # by zero is a bare DBAPIError.
        raise SandboxError(
            "query_data_error", "The query failed while processing this data"
        ) from exc


def _raised_by(exc: DBAPIError) -> str | None:
    """The PostgreSQL function that raised the error."""
    # SQLAlchemy's asyncpg adapter keeps the original exception as its cause.
    cause = getattr(exc.orig, "__cause__", None)
    return getattr(cause, "server_source_function", None)


def _raise_caller_error(message: str, exc: Exception) -> NoReturn:
    raise SandboxError("invalid_query", message) from exc


def _offset_in(exc: DBAPIError, sql: str) -> int | None:
    """Where in ``sql`` PostgreSQL placed the error, or None if it is outside it."""
    # SQLAlchemy's asyncpg adapter keeps the original exception as its cause.
    position = getattr(getattr(exc.orig, "__cause__", None), "position", None)
    if position is None:
        return None
    # 1-based, and counted in characters over the wrapped statement.
    offset = int(position) - 1 - (exc.statement or "").index(sql)
    return offset if 0 <= offset < len(sql) else None


def _name_at(
    sql: str, offset: int | None, written: str, *, qualifier: bool = False
) -> str | None:
    """The identifier at ``offset`` without its schema, as the caller spelled it.

    ``qualifier`` asks for the table or alias in front of the column instead.
    """
    match = None if offset is None else _NAME_RE.match(sql, offset)
    if match is None:
        return None
    parts = re.findall(_IDENTIFIER, match["name"])
    if qualifier:
        parts = (parts if match["star"] else parts[:-1])[-1:]
    parts = parts[-2:]
    if not parts or any(
        len(part) > _MAX_NAME_CHARS or part not in written for part in parts
    ):
        return None
    return ".".join(parts)
