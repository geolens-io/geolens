"""CQL2 text parser: the installed pygeofilter grammar with two corrections.

pygeofilter 0.4.0 gives AND and OR the same precedence, accepts only a single
predicate after NOT, and has no escape for a quote inside a string. Its main
branch fixes these in pull requests 170 and 171 of
https://github.com/geopython/pygeofilter, which no release includes yet.

Only the rules those changes touch are carried here. They override the rules of
the same name in the installed grammar, so everything else still comes from the
installed package. ``test_cql2_text_grammar.py`` fails once the installed
package parses these filters by itself; this module can then be deleted. Two
methods would be lost: ``neg`` lets a minus sign stand before a property, and
``DATETIME`` reads a timestamp without a natural-language date library.

The grammar rules and ``SINGLE_QUOTED`` are adapted from pygeofilter:

    Copyright (C) 2021 EOX IT Services GmbH

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in
    all copies of this Software or works derived from this Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
    THE SOFTWARE.
"""

import functools
import re
from datetime import datetime
from pathlib import Path
from typing import Any

# A quote inside a string is written '' or \'.
STRING_LITERAL = r"'(?:[^'\\]|\\.|'')*'"

# AND binds tighter than OR, and NOT tighter than both. The added rule names are
# prefixed so that a later pygeofilter grammar can't already define them.
_OVERRIDES = rf"""
%override ?condition: geolens_and
                    | condition "OR"i geolens_and -> or_
?geolens_and: condition_1
             | geolens_and "AND"i condition_1 -> and_
%override ?condition_1: geolens_operand
                      | "NOT"i geolens_operand -> not_
?geolens_operand: predicate
                 | "(" condition ")"
%override SINGLE_QUOTED: /{STRING_LITERAL}/
"""


def _unescape(match: re.Match[str]) -> str:
    # Other backslashes stay: LIKE reads them as its own escapes.
    return "'" if match[0] == "''" or match[1] == "'" else match[0]


def read_timestamp(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        # Python describes this one in terms of its own timedelta class.
        if "timedelta" in str(exc):
            raise ValueError("a timestamp's offset must be under 24 hours") from exc
        raise


@functools.cache
def _parser() -> Any:
    from lark import Lark, v_args
    from pygeofilter import ast
    from pygeofilter.parsers.cql2_text import parser as installed

    class Transformer(installed.CQLTransformer):
        def SINGLE_QUOTED(self, token: str) -> str:
            return re.sub(r"''|\\(.)", _unescape, token[1:-1], flags=re.DOTALL)

        def DATETIME(self, token: str) -> datetime:
            return read_timestamp(token)

        @v_args(inline=True)
        def neg(self, value: Any) -> Any:
            return ast.Mul(-1, value) if isinstance(value, ast.Node) else -value

    grammar = Path(installed.__file__).with_name("grammar.lark")
    return Lark(
        grammar.read_text(encoding="utf-8") + _OVERRIDES,
        parser="lalr",
        maybe_placeholders=False,
        transformer=Transformer(),
        import_paths=[str(grammar.parent.parent)],
        source_path=str(grammar),
    )


def parse(filter_expr: str) -> Any:
    """Parse a CQL2 text filter into a pygeofilter AST.

    Raises lark's ``UnexpectedInput`` subclasses on a syntax error.
    """
    return _parser().parse(filter_expr)
