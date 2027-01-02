#!/usr/bin/env python3
"""Tests for the text release.yml publishes: the GitHub notes and the email.

Pure stdlib. The sections are trimmed from real CHANGELOG entries.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_version_coherence as cvc  # noqa: E402
import render_release_text as rrt  # noqa: E402

REPO = "geolens-io/geolens"
PASS = FAIL = 0


def check(msg: str, passed: bool, detail: object = "") -> None:
    global PASS, FAIL
    PASS += passed
    FAIL += not passed
    print(f"{'ok' if passed else 'not ok'} {PASS + FAIL} - {msg}")
    if not passed and detail != "":
        print(f"  got: {detail!r}")


DECISIONS = {(True, True): "send", (True, False): "skip", (False, False): "draft"}


def render(tag: str, changelog: str) -> tuple[str | None, str | None]:
    """Run the script on a CHANGELOG and return its notes and email."""
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp, "CHANGELOG.md")
        path.write_text(changelog)
        cvc.CHANGELOG = path
        rrt.main(tag, REPO, f"{tmp}/out")
        files = [pathlib.Path(tmp, "out", name) for name in ("notes.md", "email.md")]
        notes, email = (f.read_text() if f.exists() else None for f in files)
        decision = pathlib.Path(tmp, "out", "decision").read_text()
        expected = DECISIONS[notes is not None, email is not None]
        check(f"{tag} decides {expected}", decision == f"{expected}\n", decision)
        return notes, email


SECURITY_PATCH = """## [1.38.1] - 2027-01-02

This release fixes a security problem in CQL2 filters. Upgrade soon if people
outside your organization can reach your instance. An instance on 1.38.0 moves
to 1.38.1 with no migration.

**Upgrading from 1.38.0?** Read requests now stop after 60 seconds, and some
CQL2 filters that 1.38.0 accepted get a `400`. See
[Upgrading to 1.38.1](UPGRADING.md#upgrading-to-1381).

### Security

- A CQL2 filter sent to catalog search, the OGC API or another dataset route
  could use enough processor time or memory to make the API unavailable.

### Changed

- CQL2 filters are checked more strictly. See
  [Upgrading](UPGRADING.md#check-scripts-that-send-cql2-filters).
- Read requests stop after 60 seconds:
  - a nested item is part of the bullet above it.

## [1.38.0] - 2027-01-01

- an older release
"""

MINOR = """## [1.38.0] - 2027-01-01

The catalog's **Needs attention** filter shows missing sources and failed
refreshes for datasets you can edit. On a tablet, tap **Layers** in the
map builder to open the full layer list when the sidebar collapses.

**Upgrading from 1.37?** Start with the [checklist](UPGRADING.md#from-137).
Pause scheduled publishes of version 2 manifests. The first run can undo
sharing changes made in GeoLens. The guide also covers running jobs,
service imports that hold credentials, reserved export folders, the
PostgreSQL 18.7 restart and recovery after a partial upgrade.

In a rolling upgrade, **stop every 1.37 worker** before you run migrations
0114 to 0121. Keep those workers stopped until you replace them. Running
1.37 API instances can keep serving during migration, but don't restart
them on the new schema. `scripts/upgrade.sh` stops both the API and the
worker. From 1.38, `docker compose stop` gives them time to finish work.
The stop that replaces the 1.37 containers still interrupts running jobs.

Two of the eight migrations change existing rows.

- **0114 pauses every row retention rule.** Wait until every API instance
  runs 1.38. An owner or admin with `edit_metadata` should then check the
  date column and the number of rows due for deletion. Saving the rule
  resumes it.
- **0119 removes account names** from analysis lineage sentences that
  still match the generated text.

Short closing line.

### Added

- one
- two

### Fixed

- one
"""

PLAIN_PATCH = """## [1.30.1] - 2026-11-08

An instance on 1.30.0 moves to 1.30.1 with no migration.

### Fixed

- A raster mosaic gets its own overview the next time it is rebuilt.
"""

# --- which releases send an email --------------------------------------------
notes, email = render("v1.38.1", SECURITY_PATCH)
check("a patch release with a security fix sends an email", email is not None)
check(
    "the notes hold this release's section only",
    notes is not None and "nested item" in notes and "older release" not in notes,
    notes,
)
email = email or ""
check(
    "a short lead is kept whole, in order, with its links absolute",
    email.startswith(
        SECURITY_PATCH.split("\n\n", 1)[1]
        .split("\n\n### ")[0]
        .replace(
            "(UPGRADING.md",
            f"(https://github.com/{REPO}/blob/v1.38.1/UPGRADING.md",
        )
        + "\n\nThis release has 2 changes and 1 security fix.\n\n"
    ),
    email,
)
check(
    "the email ends with both links and the subscribe form",
    email.endswith(
        f"[full release notes](https://github.com/{REPO}/releases/tag/v1.38.1) and the "
        f"[upgrade guide](https://github.com/{REPO}/blob/v1.38.1/UPGRADING.md).\n\n"
        "{{ subscribe_form }}\n"
    ),
    email,
)

notes, email = render("v1.30.1", PLAIN_PATCH)
check("a patch release with no security fix sends none", email is None, email)
check("it still gets its release notes", "raster mosaic" in (notes or ""), notes)
check(
    "a Security heading with no bullets sends none",
    render("v1.30.1", PLAIN_PATCH + "\n### Security\n\nNone.\n")[1] is None,
)
check("a prerelease sends none", render("v1.38.0-rc.1", MINOR)[1] is None)
check(
    "a prerelease's notes link to its own tag",
    "/blob/v1.38.0-rc.1/UPGRADING.md#from-137)"
    in (render("v1.38.0-rc.1", MINOR)[0] or ""),
)
check(
    "1.30.10 is a patch release",
    render("v1.30.10", PLAIN_PATCH.replace("1.30.1]", "1.30.10]"))[1] is None,
)

# --- the word limit ----------------------------------------------------------
_, email = render("v1.38.0", MINOR)
email = email or ""
lead = email.split("This release has")[0]
check("a minor release sends an email", bool(email))
check("a long lead stops within the limit", 150 < len(lead.split()) <= 200, lead)
check("a list is dropped whole", "0114 pauses" not in lead and "0119" not in lead, lead)
check("nothing after the first dropped block is kept", "Short closing" not in lead)
check(
    "the paragraph that introduces a dropped list goes with it",
    lead.endswith("still interrupts running jobs.\n\n"),
    lead,
)
long_list = "- item\n" * 101
check(
    "the first block is kept even when it introduces a dropped list",
    rrt.email_body(f"Intro.\n\n{long_list}", REPO, "v1.2.0").startswith(
        "Intro.\n\nRead the"
    ),
)
long_block = "word " * 300
check(
    "the first block is kept even over the limit",
    rrt.email_body(f"\n{long_block}\n\nsecond\n", REPO, "v1.2.0").startswith(
        long_block.strip() + " \n\nRead the"
    ),
)
check(
    "a list with blank lines between its items is one block",
    rrt.lead_blocks("intro\n\n- a\n\n  more\n\n- b\n\nafter\n")
    == ["intro", "- a\n\n  more\n\n- b", "after"],
)

# --- no lead -----------------------------------------------------------------
_, email = render("v1.40.0", "## [1.40.0]\n\n### Fixed\n\n- a\n")
check(
    "a section with no lead opens with one sentence",
    (email or "").startswith("GeoLens 1.40.0 is out.\n\nThis release has 1 fix.\n\n"),
    email,
)

# --- the count line ----------------------------------------------------------
ALL = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
for bullets, expected in {
    1: "1 addition, 1 change, 1 deprecation, 1 removal, 1 fix and 1 security fix",
    2: "2 additions, 2 changes, 2 deprecations, 2 removals, 2 fixes and 2 security fixes",
}.items():
    section = "".join(f"### {name}\n\n" + "- x\n" * bullets for name in ALL)
    line = rrt.count_line(section)
    check(f"counts of {bullets}", line == f"This release has {expected}.", line)
check(
    "headings with no bullets and other headings are left out",
    rrt.count_line("### Added\n\n### Fixed\n- a\n- b\n### Internal\n- c\n")
    == "This release has 2 fixes.",
)
check("no bullets, no line", rrt.count_line("text\n- in the lead\n") == "")
check("no bullets, no gap", "\n\n\n" not in rrt.email_body("text", REPO, "v1.2.0"))

# --- links -------------------------------------------------------------------
BLOB = f"https://github.com/{REPO}/blob/v1.2.0"
for source, expected in {
    "[a](UPGRADING.md)": f"[a]({BLOB}/UPGRADING.md)",
    "[a](./RUNBOOK.md#8-x)": f"[a]({BLOB}/RUNBOOK.md#8-x)",
    "[wrapped\n  text](docs/adr/a.md)": f"[wrapped\n  text]({BLOB}/docs/adr/a.md)",
    "[`code`](UPGRADING.md)": f"[`code`]({BLOB}/UPGRADING.md)",
}.items():
    got = rrt.absolute_links(source, REPO, "v1.2.0")
    check(f"rewritten: {source!r}", got == expected, got)
for source in (
    "[a](https://example.com/UPGRADING.md#x)",
    "![a](https://example.com/a.png)",
    "[a](#anchor)",
    "[a](/rooted)",
    "[a](mailto:a@example.com)",
    "`[a](UPGRADING.md)`",
):
    got = rrt.absolute_links(source, REPO, "v1.2.0")
    check(f"left alone: {source}", got == source, got)

# --- no section: release.yml publishes its commit-subject fallback ------------
for name, changelog in {
    "a missing section": "## [1.4.0]\n- old\n",
    "a whitespace-only section": "## [1.5.0]\n  \n\t\n\n## [1.4.0]\n- old\n",
}.items():
    check(f"{name} writes no text", render("v1.5.0", changelog) == (None, None))

print(f"1..{PASS + FAIL}")
print(f"# {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
