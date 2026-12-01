"""Quoted identifiers and quoted runs for SQL that SQLAlchemy ``text()`` compiles."""

from __future__ import annotations

import re

_QUOTED_RUN = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")


def _compiler_patterns_escaped(match: re.Match[str]) -> str:
    run = match.group(0)
    if "%(" not in run and "__[" not in run:
        return run
    escaped = run.replace("\\", "\\\\").replace("%", "\\0025")
    return "U&" + escaped.replace("[", "\\005B")


def sql_for_text(sql: str) -> str:
    """``sql`` written so ``text()`` on asyncpg compiles it back to the same SQL.

    ``sql`` is a validated filter render or a quoted name, whose ``:`` and
    ``%`` characters are all inside quotes. text() reads ``:name`` as a bind,
    so each colon is escaped as ``\\:``. The compiler then rewrites every
    ``%(name)s`` in the statement as a positional parameter, quoted or not,
    with no escape for it, and does the same to ``__[POSTCOMPILE_name]`` and
    ``__[SCHEMA_name]`` when the statement has such parameters. So a quoted
    run holding ``%(`` or ``__[`` is written in PostgreSQL's ``U&`` form with
    each percent as ``\\0025`` and each bracket as ``\\005B``: the same value
    or name. A ``U&`` string literal needs ``standard_conforming_strings`` on;
    a ``U&`` identifier reads the same either way.
    """
    return _QUOTED_RUN.sub(_compiler_patterns_escaped, sql).replace(":", "\\:")


def quote_ident(name: str) -> str:
    """``name`` as a double-quoted identifier, for SQL that runs as written."""
    return '"' + name.replace('"', '""') + '"'


def quote_ident_for_text(name: str) -> str:
    """``name`` as a quoted identifier that ``text()`` compiles back to ``name``.

    Use it for every column or table name interpolated into ``text()``. It is
    not validation: callers still check the name against the table.
    """
    return sql_for_text(quote_ident(name))
