"""Story rendering for the export bundle."""

from __future__ import annotations

import json
import random
import signal
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path

import pytest

from geolens_cli import arcgis_story_markdown as story

FIXTURES = Path(__file__).parent / "fixtures" / "arcgis_story"
WEB_MAP = "b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1"


def _link(item_id: str) -> str:
    return f"https://maps.example/{item_id}"


def test_a_storymap_renders_to_the_golden_markdown():
    data = json.loads((FIXTURES / "storymap_data.json").read_text())

    text = story.render_storymap(data, title="Fallback", map_link=_link)

    assert text == (FIXTURES / "storymap_expected.md").read_text()


def test_a_map_node_links_to_the_url_the_resolver_names():
    data = json.loads((FIXTURES / "storymap_data.json").read_text())

    text = story.render_storymap(data, title="t", map_link=lambda i: f"geolens/{i}")

    assert f"(geolens/{WEB_MAP})" in text


def test_a_story_without_a_cover_is_headed_by_the_item_title():
    data = {"root": "a", "nodes": {"a": {"type": "story", "children": []}}}

    assert story.render_storymap(data, title="My story", map_link=_link) == (
        "# My story\n"
    )


def test_a_cyclic_tree_does_not_loop():
    data = {"root": "a", "nodes": {"a": {"type": "story", "children": ["a"]}}}

    assert story.render_storymap(data, title="t", map_link=_link).startswith("# t")


def test_a_classic_story_map_renders_entries_and_maps():
    data = {
        "values": {
            "title": "Classic",
            "subtitle": "Sub",
            "story": {
                "entries": [
                    {
                        "title": "First",
                        "contents": "<p>Hello <b>there</b></p>",
                        "media": {"type": "webmap", "webmap": {"id": WEB_MAP}},
                    },
                    {
                        "title": "Second",
                        "media": {"image": {"url": "https://x.org/a.png"}},
                    },
                ]
            },
        }
    }

    text = story.render_classic(data, title="t", map_link=_link)

    assert text == (
        "# Classic\n\nSub\n\n## First\n\nHello **there**\n\n"
        f"[Map]({_link(WEB_MAP)})\n\n## Second\n\n![](https://x.org/a.png)\n"
    )


def test_a_classic_page_without_a_story_renders_nothing():
    assert (
        story.render_classic({"values": {"title": "x"}}, title="t", map_link=_link)
        is None
    )


def _tour() -> dict:
    return json.loads((FIXTURES / "tour_data.json").read_text())


def test_a_guided_tour_renders_each_place_in_order():
    text = story.render_storymap(_tour(), title="t", map_link=_link)

    assert text == (
        "# Blue Ways\n\nPaddle trails.\n\n"
        "### Downtown Blue Way\n\n*Location: 34.74273, -77.43146*\n\n"
        "![](resources/one.png)\n\n![Marina](resources/two.png)\n\n"
        "Three city **parks**.\n\n"
        "### River Blue Way\n\n*Location: 34.70000, -77.40000*\n\n"
        "![](resources/three.jpg)\n\nA longer route.\n\n"
        "Inside an unknown node.\n"
    )


def test_every_text_and_image_of_a_story_reaches_the_markdown():
    data = _tour()

    text = story.render_storymap(data, title="t", map_link=_link)

    for node in data["nodes"].values():
        if node["type"] == "text":
            assert story.inline_markdown(node["data"]["text"]) in text
    for resource in data["resources"].values():
        assert f"resources/{resource['data']['resourceId']}" in text


def test_an_unknown_node_with_nothing_in_it_is_a_comment():
    data = {
        "root": "a",
        "nodes": {"a": {"type": "story", "children": ["b"]}, "b": {"type": "widget"}},
    }

    assert "<!-- unsupported node type: widget -->" in story.render_storymap(
        data, title="t", map_link=_link
    )


def test_local_image_links_encode_characters_a_link_would_misread():
    data = {
        "root": "a",
        "nodes": {
            "a": {"type": "story", "children": ["b"]},
            "b": {"type": "image", "data": {"image": "r"}},
        },
        "resources": {"r": {"type": "image", "data": {"resourceId": "a#b?c d(1).png"}}},
    }

    text = story.render_storymap(data, title="t", map_link=_link)

    assert "![](resources/a%23b%3Fc%20d%281%29.png)" in text


def test_classic_story_contents_keep_their_paragraph_boundaries():
    data = {
        "values": {
            "story": {
                "entries": [
                    {
                        "title": "T",
                        "contents": "<p>First</p><p>Second <b>bold</b></p><div>Third</div>",
                    }
                ]
            }
        }
    }

    text = story.render_classic(data, title="t", map_link=_link)

    assert "First\n\nSecond **bold**\n\nThird" in text


def test_a_tour_with_invalid_geometries_still_renders_its_text():
    data = _tour()
    data["nodes"]["n-tourmap"]["data"]["geometries"] = ["not", "a", "mapping"]

    text = story.render_storymap(data, title="t", map_link=_link)

    assert "### Downtown Blue Way" in text and "Location:" not in text


def test_an_image_missing_from_the_saved_set_becomes_a_comment():
    data = _tour()

    text = story.render_storymap(
        data, title="t", map_link=_link, available={"one.png", "three.jpg"}
    )

    assert "![](resources/one.png)" in text and "two.png" not in text
    assert "<!-- image not saved in the export -->" in text


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ("<strong>Bio: </strong>The artist", "**Bio:** The artist"),
        ("<strong>Bio:</strong>The artist", "**Bio:**&#8203;The artist"),
        ("The<strong>(note)</strong>s", "The&#8203;**(note)**&#8203;s"),
        ("<strong> </strong>x", "x"),
        ("<b><i>both</i></b>", "***both***"),
        ("<b>a</b><i>b</i>", "**a**&#8203;*b*"),
        ("<b>a</b><b>b</b>", "**ab**"),
        ("<em><em>x</em></em>", "*x*"),
        ("word<em> spaced </em>word", "word *spaced* word"),
        (
            "<b><a href='https://x.org/a'>Bio</a></b>The",
            "[**Bio**](https://x.org/a)The",
        ),
        ("<b>unclosed", "**unclosed**"),
        ("<a href='https://x.org/a'>unclosed", "[unclosed](https://x.org/a)"),
        ("Wow!<a href='https://x.org/a'>link</a>", "Wow\\![link](https://x.org/a)"),
        (
            "a *b* c_d `e` [f] &lt;g&gt; &amp;copy; \\",
            r"a \*b\* c\_d \`e\` \[f\] \<g> \&copy; \\",
        ),
        ("line<br>", "line"),
        ("~~~<br>code", "\\~~~\\\ncode"),
        (
            "- one<br>+ two<br># three<br>&gt; four<br>1. five",
            "\\- one\\\n\\+ two\\\n\\# three\\\n\\> four\\\n1\\. five",
        ),
    ],
)
def test_text_becomes_markdown_the_story_reader_shows_as_written(html, markdown):
    # Each expected form was checked with micromark, the CommonMark parser
    # behind the reader's react-markdown: emphasis where the HTML had it,
    # and every other character shown as written.
    assert story.inline_markdown(html) == markdown


@pytest.mark.parametrize(
    "html",
    [
        "<em>a</em><strong>.b</strong>",
        "<i>a.</i><b>b</b>",
        "<i>wCd?</i><strong>The</strong>…",
    ],
)
def test_emphasis_beside_punctuation_is_written_in_one_pass(html):
    with _deadline(2):
        markdown = story.inline_markdown(html)

    assert _visible(markdown) == _expected(html)


def test_a_link_the_reader_would_not_follow_keeps_only_its_text():
    assert story.inline_markdown(
        "<b>a<a href='javascript:x'>q</a>b</b> <a href='mailto:g@x.org'>m</a>"
    ) == ("**aqb** [m](mailto:g@x.org)")
    assert story.inline_markdown("<a href='javascript:x'>a<br>b</a>") == "a\\\nb"


def test_many_links_are_written_in_linear_time():
    html = "<a href='https://x.org/a'>a</a> " * 100_000

    with _deadline(3):
        markdown = story.inline_markdown(html)

    assert markdown.count("](https://x.org/a)") == 100_000


def test_a_break_in_a_heading_becomes_a_space():
    assert story.text_block({"type": "h3", "text": "One<br>Two"}) == "### One Two"


def test_random_inline_html_keeps_its_text():
    rng = random.Random(4329)
    words = [
        "ab",
        "Bio",
        ":",
        ".",
        "(",
        "!",
        "*",
        "**",
        "_",
        "[",
        "]",
        "-",
        "1.",
        " ",
        "&nbsp;",
    ]
    for _ in range(500):
        parts, open_tags = [], []
        for _ in range(rng.randint(1, 12)):
            pick = rng.random()
            if pick < 0.6:
                parts.append(rng.choice(words))
            elif pick < 0.65:
                parts.append("<br>")
            elif pick < 0.85:
                tag = rng.choice(["b", "strong", "i", "em", "a"])
                parts.append(
                    '<a href="https://x.test/p">' if tag == "a" else f"<{tag}>"
                )
                open_tags.append(tag)
            elif open_tags:
                parts.append(f"</{open_tags.pop()}>")
        html = "".join(parts)

        with _deadline(2):
            markdown = story.inline_markdown(html)

        assert _visible(markdown) == _expected(html), (html, markdown)


@contextmanager
def _deadline(seconds: int):
    """Fail past *seconds* where the platform has SIGALRM; elsewhere (Windows)
    run the check without a time limit."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def stop(*_):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _expected(html: str) -> str:
    """The text a browser shows for *html*."""

    class Text(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.text = ""

        def handle_starttag(self, tag, attrs) -> None:
            self.text += "\n" if tag == "br" else ""

        def handle_data(self, data) -> None:
            self.text += data

    parser = Text()
    parser.feed(html)
    parser.close()
    return " ".join(parser.text.split())


def _visible(markdown: str) -> str:
    """The text CommonMark shows for the inline Markdown this module writes:
    escapes resolved, emphasis markers, link brackets and targets dropped."""
    text, i = "", 0
    markdown = markdown.replace("&#8203;", "")
    while i < len(markdown):
        char = markdown[i]
        if char == "\\" and i + 1 < len(markdown):
            text, i = text + markdown[i + 1], i + 2
        elif char == "]" and markdown[i + 1 : i + 2] == "(":
            i = markdown.index(")", i) + 1
        elif char not in "*[":
            text, i = text + char, i + 1
        else:
            i += 1
    return " ".join(text.split())
