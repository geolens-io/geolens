#!/usr/bin/env python3
"""Write a release's GitHub notes and its email from its CHANGELOG section.

    render_release_text.py TAG OWNER/REPO OUT_DIR

`notes.md` is the section with its relative links made absolute. `email.md` is
a short digest of it, written only for a release that sends an email.
`decision` holds one word for the workflow: `send`, `skip` or `draft`. A tag
whose section is missing or blank gets `draft` and no text.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from check_version_coherence import _changelog_section

LEAD_WORDS = 200

COUNTED = {
    "Added": ("addition", "additions"),
    "Changed": ("change", "changes"),
    "Deprecated": ("deprecation", "deprecations"),
    "Removed": ("removal", "removals"),
    "Fixed": ("fix", "fixes"),
    "Security": ("security fix", "security fixes"),
}

_BULLET = re.compile(r"[-*+] ")
_LIST_START = re.compile(r"([-*+]|\d+[.)]) ")
# A code span is matched first, so a link shown inside one stays as written.
_CODE_OR_TARGET = re.compile(r"(`+)(?:(?!\n\s*\n).)+?\1|\]\(([^)\s]+)", re.DOTALL)
_NOT_RELATIVE = re.compile(r"[a-z][a-z0-9+.-]*:|[#/]", re.IGNORECASE)


def absolute_links(text: str, repo: str, tag: str) -> str:
    """Point each link to a repository file at that file in the tag."""

    def rewrite(match: re.Match[str]) -> str:
        target = match[2]
        if target is None or _NOT_RELATIVE.match(target):
            return match[0]
        path = target.removeprefix("./")
        return f"](https://github.com/{repo}/blob/{tag}/{path}"

    return _CODE_OR_TARGET.sub(rewrite, text)


def bullet_counts(section: str) -> dict[str, int]:
    """Top-level bullets under each Keep a Changelog heading that has any."""
    counts = dict.fromkeys(COUNTED, 0)
    heading = ""
    for line in section.splitlines():
        if line.startswith("### "):
            heading = line[4:].strip()
        elif heading in counts and _BULLET.match(line):
            counts[heading] += 1
    return {name: count for name, count in counts.items() if count}


def sends_email(tag: str, section: str) -> bool:
    """Minor and major releases send one, and so does any security release."""
    if "-" in tag:
        return False
    return tag.endswith(".0") or "Security" in bullet_counts(section)


def lead_blocks(section: str) -> list[str]:
    """The blocks above the first `### ` heading, each list kept whole."""
    lead = re.split(r"^### ", section, maxsplit=1, flags=re.MULTILINE)[0]
    blocks: list[str] = []
    for block in re.split(r"\n\s*\n", lead.strip("\n")):
        if not block.strip():
            continue
        in_list = blocks and _LIST_START.match(blocks[-1])
        if in_list and (_LIST_START.match(block) or block[0].isspace()):
            blocks[-1] += f"\n\n{block}"
        else:
            blocks.append(block)
    return blocks


def count_line(section: str) -> str:
    parts = [
        f"{count} {COUNTED[name][count != 1]}"
        for name, count in bullet_counts(section).items()
    ]
    if not parts:
        return ""
    listed = " and ".join(filter(None, [", ".join(parts[:-1]), parts[-1]]))
    return f"This release has {listed}."


def email_body(section: str, repo: str, tag: str) -> str:
    """The lead up to the word limit, what the release holds, and the links."""
    blocks = lead_blocks(section) or [f"GeoLens {tag.removeprefix('v')} is out."]
    body = blocks[:1]
    words = len(blocks[0].split())
    for block in blocks[1:]:
        words += len(block.split())
        if words > LEAD_WORDS:
            # A paragraph that introduces a list says little without it.
            if _LIST_START.match(block) and len(body) > 1:
                body.pop()
            break
        body.append(block)
    if counts := count_line(section):
        body.append(counts)
    url = f"https://github.com/{repo}"
    body.append(
        f"Read the [full release notes]({url}/releases/tag/{tag}) and the "
        f"[upgrade guide]({url}/blob/{tag}/UPGRADING.md)."
    )
    # Buttondown shows the form only on the web archive page, and its check
    # before sending warns when an email has none.
    body.append("{{ subscribe_form }}")
    return absolute_links("\n\n".join(body), repo, tag) + "\n"


def main(tag: str, repo: str, out_dir: str) -> None:
    # A prerelease has no section of its own; its notes are the release's.
    section = _changelog_section(tag.removeprefix("v").split("-", 1)[0]) or ""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    decision = "draft"
    if section.strip():
        decision = "send" if sends_email(tag, section) else "skip"
        (out / "notes.md").write_text(absolute_links(section, repo, tag) + "\n")
    if decision == "send":
        (out / "email.md").write_text(email_body(section, repo, tag))
    (out / "decision").write_text(f"{decision}\n")
    print(f"{tag}: {decision}")


if __name__ == "__main__":
    main(*sys.argv[1:])
