"""One spelling of a caller's statement that sqlglot and PostgreSQL read alike.

The validator reads a statement with sqlglot and PostgreSQL runs it, so any
text the two split into different words would run something that was never
checked. The statement is therefore rebuilt from sqlglot's tokens, and only the
rebuilt text is validated and run.
"""

from __future__ import annotations

import re
import string

import sqlglot
from sqlglot.tokens import Token, TokenType

from app.platform.sql_text import quote_ident

# str.isspace() accepts more than PostgreSQL does, such as U+00A0.
_BLANK_RE = re.compile(r"[ \t\n\r\f]*")
_PLAIN_RE = re.compile(r"[ -~\t\n\r\f]*")
_WORD_OR_QUOTE_RE = re.compile(r"[\w$'\"]")
# PostgreSQL folds an unquoted name in ASCII only.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_PREFIXED_STRINGS = frozenset(
    {
        TokenType.BIT_STRING,
        TokenType.BYTE_STRING,
        TokenType.HEX_STRING,
        TokenType.NATIONAL_STRING,
        TokenType.UNICODE_STRING,
    }
)
STRING_TOKENS = _PREFIXED_STRINGS | {TokenType.STRING, TokenType.HEREDOC_STRING}


def canonical_statement(sql: str) -> str:
    """``sql`` without its comments and trailing ``;``, in one unambiguous spelling.

    Plain names, literals and ordinary blanks stay as the caller wrote them,
    except that ``values`` is quoted where it is a name.
    Raises ``SqlglotError`` for text that has no such spelling.
    """
    # The driver sends the statement as a NUL-terminated string.
    if "\0" in sql:
        raise sqlglot.errors.TokenError("NUL character")
    canonical = _respell(sql)
    if _respell(canonical) != canonical:
        raise sqlglot.errors.TokenError("No unambiguous spelling")
    return canonical


def _respell(sql: str) -> str:
    tokens = sqlglot.tokenize(sql, dialect="postgres")
    while tokens and tokens[-1].token_type == TokenType.SEMICOLON:
        tokens.pop()
    spelled = ""
    previous: Token | None = None
    decoded = False
    end = 0
    for token, following in zip(tokens, [*tokens[1:], None]):
        gap = sql[end : token.start]
        source = sql[token.start : token.end + 1]
        end = token.end + 1
        if token.token_type == TokenType.UESCAPE and decoded:
            # Already applied to the name in front of it.
            continue
        decoded = token.token_type == TokenType.IDENTIFIER and source[0] in "uU"
        word = _word(token, source, decoded)
        if (
            token.token_type == TokenType.VALUES
            and source.isascii()
            and (following is None or following.token_type != TokenType.L_PAREN)
        ):
            # PostgreSQL reads a row list only before a parenthesis, and a name
            # elsewhere. sqlglot reads a row list in FROM either way.
            word = quote_ident(source.lower())
        if not word:
            # A command such as SHOW ends in an empty word before a blank.
            continue
        if previous is not None:
            spelled += _separator(previous, token, gap, spelled[-1], word[0])
        spelled += word
        previous = token
    return spelled


def _word(token: Token, source: str, decoded: bool) -> str:
    if decoded:
        return quote_ident(token.text)
    if (
        _PLAIN_RE.fullmatch(source)
        or token.token_type in STRING_TOKENS
        or token.token_type == TokenType.IDENTIFIER
    ):
        return source
    # ORDER BY and its like are one token, blanks included.
    return " ".join(
        # sqlglot finds keywords after Unicode case mapping, where U+017F is an S.
        # No PostgreSQL keyword holds a non-ASCII letter, so this is a name.
        part if part.isascii() else quote_ident(part.translate(_ASCII_LOWER))
        for part in source.split()
    )


def _separator(previous: Token, token: Token, gap: str, last: str, first: str) -> str:
    if previous.token_type in _PREFIXED_STRINGS and token.token_type == (
        TokenType.STRING
    ):
        # Across a line break PostgreSQL would continue the first literal, with
        # that literal's escapes.
        return " "
    if gap:
        return gap if _BLANK_RE.fullmatch(gap) else "\n"
    # Neighbours PostgreSQL would read as one word, or as the start of a comment.
    merges = (
        (_WORD_OR_QUOTE_RE.match(last) and _WORD_OR_QUOTE_RE.match(first))
        or (last == "&" and first in "'\"")
        or last + first in ("--", "/*")
    )
    return " " if merges else ""
