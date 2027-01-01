"""Checks on the words of a statement that hold whatever its parse tree says.

The validator checks sqlglot's tree and PostgreSQL runs the statement's text. A
builder in sqlglot that leaves an argument out of the tree would leave it
unchecked, so these read the tokens of the text that will run.
"""

from __future__ import annotations

import re

import sqlglot
import structlog
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

from app.platform.sandbox.schemas import SandboxError
from app.platform.sandbox.statement_text import STRING_TOKENS

logger = structlog.stdlib.get_logger(__name__)

# What can stand before a parenthesis without calling a function: PostgreSQL's
# keywords, and a few words of its grammar that no function is named after. LIKE
# and OVERLAPS are also harmless functions. A database test checks each of them.
GRAMMAR_WORDS: frozenset[str] = frozenset(
    {
        "all",
        "and",
        "any",
        "as",
        "asymmetric",
        "between",
        "both",
        "case",
        "cube",
        "distinct",
        "else",
        "except",
        "exists",
        "fetch",
        "filter",
        "first",
        "for",
        "from",
        "group",
        "having",
        "ilike",
        "in",
        "intersect",
        "join",
        "lateral",
        "leading",
        "like",
        "limit",
        "materialized",
        "next",
        "not",
        "offset",
        "on",
        "or",
        "over",
        "overlaps",
        "placing",
        "repeatable",
        "rollup",
        "select",
        "some",
        "symmetric",
        "then",
        "trailing",
        "union",
        "using",
        "values",
        "variadic",
        "when",
        "where",
        "zone",
        # sqlglot reads each of these as one word.
        "group by",
        "grouping sets",
        "order by",
        "partition by",
        "similar to",
        # A type with a length, before a literal.
        "bit",
        "char",
        "character",
        "dec",
        "decimal",
        "float",
        "interval",
        "nchar",
        "numeric",
        "time",
        "timestamp",
        "varchar",
    }
)

# The rest of PostgreSQL's grammar. None of these words reads anything by itself.
KEYWORDS: frozenset[str] = GRAMMAR_WORDS | {
    "asc",
    "at",
    "by",
    "cross",
    "current",
    "current_date",
    "current_time",
    "current_timestamp",
    "day",
    "desc",
    "double",
    "end",
    "escape",
    "exclude",
    "false",
    "following",
    "full",
    "groups",
    "hour",
    "inner",
    "is",
    "isnull",
    "last",
    "left",
    "localtime",
    "localtimestamp",
    "minute",
    "month",
    "natural",
    "no",
    "notnull",
    "null",
    "nulls",
    "only",
    "ordinality",
    "others",
    "outer",
    "precision",
    "preceding",
    "range",
    "right",
    "row",
    "rows",
    "second",
    "table",
    "tablesample",
    "ties",
    "to",
    "true",
    "uescape",
    "unbounded",
    "unknown",
    "varying",
    "window",
    "with",
    "within",
    "without",
    "year",
}

# Allowed functions that sqlglot keeps no place for, or doesn't make a function node
# of. Each is harmless by its own name, so one missing from the tree does no harm.
UNPLACED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "cast",
        "ceil",
        "chr",
        "date_part",
        "extract",
        "floor",
        "initcap",
        "mod",
        "position",
        "substring",
        "trim",
    }
)

# Only a type, an alias or a sampling method can follow these.
_NEVER_BEFORE_A_CALL = frozenset(
    {TokenType.DCOLON, TokenType.ALIAS, TokenType.TABLE_SAMPLE}
)

# PostgreSQL cuts a name off after 63 bytes.
_PLAIN_NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_LIST_START = frozenset({TokenType.L_PAREN, TokenType.COMMA})
_LIST_END = frozenset({TokenType.R_PAREN, TokenType.COMMA})
_BEFORE_A_KEPT_TEXT = STRING_TOKENS | {
    TokenType.INTERVAL,
    TokenType.ARROW,
    TokenType.DARROW,
}
_WORD_END_RE = re.compile(r'[\w$"]\Z')


def reject_unreadable_notations(sql: str) -> None:
    """Reject two notations whose meaning sqlglot can lose, before it parses them."""
    tokens = sqlglot.tokenize(sql, dialect="postgres")
    for token, following in zip(tokens, [*tokens[1:], None]):
        if token.token_type == TokenType.COLON_EQ:
            logger.info("sandbox.colon_equals", sql=sql)
            raise SandboxError(
                "invalid_query", "Write a named argument as name => value, not :="
            )
        if (
            token.token_type == TokenType.OPERATOR
            and following is not None
            and following.token_type == TokenType.L_PAREN
        ):
            logger.info("sandbox.qualified_operator", sql=sql)
            raise SandboxError(
                "invalid_query", "Write an operator by itself, not as OPERATOR(...)"
            )


def reject_unexamined_calls(
    sql: str, stmt: exp.Expression, blocked: frozenset[str]
) -> None:
    """Reject a function call in ``sql`` that isn't in ``stmt``, its parse tree.

    PostgreSQL can only read a name before a parenthesis as a call, a type with
    its modifiers, a list of aliases or a keyword. Each has to be accounted for:
    a call by the function node that starts at the same character, which the
    function allowlist has checked. ``blocked`` names are refused wherever they
    are called.
    """
    examined = {
        func.meta.get("start")
        for func in stmt.find_all(exp.Func)
        if not isinstance(func, exp.Connector)
    }
    alias_lists = {
        alias.this.meta.get("start")
        for alias in stmt.find_all(exp.TableAlias)
        if alias.args.get("columns") and isinstance(alias.this, exp.Identifier)
    }
    tokens = sqlglot.tokenize(sql, dialect="postgres")
    for i, (token, following) in enumerate(zip(tokens, tokens[1:])):
        if following.token_type != TokenType.L_PAREN or not _is_word(token, sql):
            continue
        quoted = token.token_type == TokenType.IDENTIFIER
        word = _word(token)
        if word not in blocked:
            if token.start in examined:
                continue
            # sqlglot takes LIMIT or OFFSET for a table of that name after a join
            # PostgreSQL doesn't have, and the call behind it for an alias.
            if token.start in alias_lists and not _is_grammar_word(tokens, i - 1):
                continue
            first = i
            while first > 1 and tokens[first - 1].token_type == TokenType.DOT:
                first -= 2
            if first and tokens[first - 1].token_type in _NEVER_BEFORE_A_CALL:
                continue
            if word in UNPLACED_FUNCTIONS:
                continue
            if _is_grammar_word(tokens, i):
                continue
        logger.info("sandbox.unexamined_call", sql=sql, function=word)
        message = "Query uses a disallowed function"
        if not quoted and _PLAIN_NAME_RE.fullmatch(word):
            message += f": {word}"
        raise SandboxError("invalid_query", message)


def reject_unexamined_words(
    sql: str, stmt: exp.Expression, types: frozenset[str], identity: frozenset[str]
) -> None:
    """Reject ``sql`` if its parse tree ``stmt`` leaves out a name or a text.

    sqlglot marks each name, text and call with the place it was written. One that
    no node of the tree comes from was never checked, whatever it is: a column, a
    field, a table, a type. Without names only the words of the grammar, common
    ``types`` and plain values are left. Those read nothing outside a query of
    their own, and no query may be missing either, since a table can be called
    ``date``. :func:`reject_unexamined_calls` has to hold as well.

    ``identity`` keywords are refused wherever PostgreSQL could run them.
    """
    placed = {node.meta.get("start") for node in stmt.walk()}
    tokens = sqlglot.tokenize(sql, dialect="postgres")
    _reject_missing_query(sql, stmt, tokens)
    for i, token in enumerate(tokens):
        text = token.token_type in STRING_TOKENS
        if not text and not _is_word(token, sql):
            continue
        before = tokens[i - 1].token_type if i else None
        if (
            token.token_type != TokenType.IDENTIFIER
            and _word(token) in identity
            and before not in (TokenType.DOT, TokenType.ALIAS)
        ):
            raise _unexamined(sql, token)
        # PostgreSQL reads a name before a text as the text's type.
        if (
            not text
            and i + 1 < len(tokens)
            and tokens[i + 1].token_type in STRING_TOKENS
            and not _can_come_before_a_text(tokens, i, types)
        ):
            raise _unexamined(sql, token)
        if token.start in placed or _stands_alone(tokens, i):
            continue
        if before in _BEFORE_A_KEPT_TEXT if text else _is_plain(tokens, i, types):
            continue
        raise _unexamined(sql, token)


def _can_come_before_a_text(tokens: list[Token], i: int, types: frozenset[str]) -> bool:
    """Whether a word is a keyword or a common type, in a schema everyone can use.

    PostgreSQL's answer would tell another schema that exists from one that doesn't.
    """
    if i > 1 and tokens[i - 1].token_type == TokenType.DOT:
        schema = _word(tokens[i - 2])
        return schema in ("pg_catalog", "public") and _word(tokens[i]) in types
    return _word(tokens[i]) in types or _is_grammar_word(tokens, i, KEYWORDS)


def _reject_missing_query(sql: str, stmt: exp.Expression, tokens: list[Token]) -> None:
    """Reject ``sql`` unless each ``SELECT`` and ``TABLE`` in it is in the tree."""
    written = [
        token
        for i, token in enumerate(tokens)
        if token.token_type in (TokenType.SELECT, TokenType.TABLE)
        and not (i and tokens[i - 1].token_type in (TokenType.DOT, TokenType.ALIAS))
    ]
    # sqlglot wraps a VALUES list in a SELECT nobody wrote, under this alias.
    wrapped = sum(
        alias.name == "_values" and "start" not in alias.this.meta
        for alias in stmt.find_all(exp.TableAlias)
    )
    if len(written) != len(list(stmt.find_all(exp.Select))) - wrapped:
        raise _unexamined(sql, written[-1] if written else tokens[0])


def _unexamined(sql: str, token: Token) -> SandboxError:
    logger.info("sandbox.unexamined_word", sql=sql, start=token.start)
    message = "Query uses an expression that can't be checked"
    if token.token_type not in STRING_TOKENS and _PLAIN_NAME_RE.fullmatch(_word(token)):
        message += f", near {_word(token)}"
    return SandboxError("invalid_query", message)


def _stands_alone(tokens: list[Token], i: int) -> bool:
    """Whether a token is a whole argument, so a value or a column and no more.

    sqlglot rewrites some of them, such as a date format or the unit of date_trunc.
    """
    return (
        0 < i < len(tokens) - 1
        and tokens[i - 1].token_type in _LIST_START
        and tokens[i + 1].token_type in _LIST_END
    )


def _is_plain(tokens: list[Token], i: int, types: frozenset[str]) -> bool:
    """Whether a word is the grammar's, a common type's or an examined call's."""
    word = _word(tokens[i])
    following = tokens[i + 1].token_type if i + 1 < len(tokens) else None
    if following == TokenType.L_PAREN and word in UNPLACED_FUNCTIONS:
        return True
    # An argument's name, and a sampling method.
    if following == TokenType.FARROW or (
        i > 0 and tokens[i - 1].token_type == TokenType.TABLE_SAMPLE
    ):
        return True
    # The field of EXTRACT(field FROM ...).
    if i > 1 and tokens[i - 1].token_type == TokenType.L_PAREN:
        if _word(tokens[i - 2]) == "extract" and following == TokenType.FROM:
            return True
    if tokens[i].token_type == TokenType.IDENTIFIER:
        return word in types and tokens[i - 1].token_type in (
            TokenType.DCOLON,
            TokenType.ALIAS,
        )
    after_dot = i > 0 and tokens[i - 1].token_type == TokenType.DOT
    return not after_dot and (word in KEYWORDS or word in types)


def _word(token: Token) -> str:
    """The name or keyword a token spells, folded as PostgreSQL folds it."""
    if token.token_type == TokenType.IDENTIFIER:
        return token.text
    return " ".join(token.text.lower().split())


def _is_grammar_word(
    tokens: list[Token], i: int, words: frozenset[str] = GRAMMAR_WORDS
) -> bool:
    """Behind a dot or in quotes a keyword is a name like any other."""
    return (
        tokens[i].token_type != TokenType.IDENTIFIER
        and (i == 0 or tokens[i - 1].token_type != TokenType.DOT)
        and _word(tokens[i]) in words
    )


def _is_word(token: Token, sql: str) -> bool:
    return (
        token.token_type not in STRING_TOKENS
        and token.token_type != TokenType.NUMBER
        and _WORD_END_RE.search(sql[token.start : token.end + 1]) is not None
    )
