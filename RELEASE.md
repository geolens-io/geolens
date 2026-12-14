# Release manifest

This document records how a GeoLens release stays coherent: one authoritative
version number, and the set of surfaces that must agree on it. It describes the
mechanics that already exist in the repo — it is not a roadmap or a commitment
to a schedule.

## The authoritative version

The canonical version is **`backend/pyproject.toml` `[project].version`**. Every
other surface derives from it. A release is the act of stamping that single
version across the surfaces below and publishing them together.

## Surfaces that must match

A release at version `X.Y.Z` is coherent when all of these agree:

1. **Git tag + GitHub Release** — tag `vX.Y.Z` and the GitHub Release built from
   the matching `CHANGELOG.md` section.
2. **GHCR images** — `geolens-api`, `geolens-worker`, `geolens-frontend` and
   `geolens-backup`, all tagged `X.Y.Z`.
3. **PyPI packages** — `geolens` (`sdks/python/pyproject.toml`),
   `geolens-cli` (`cli/pyproject.toml`) and `geolens-mcp`
   (`mcp/pyproject.toml`), plus the MCP Registry manifest `mcp/server.json`,
   whose version and package version must match the PyPI release.
4. **npm package** — `@geolens/sdk` (`sdks/typescript/package.json`).
5. **OpenAPI + generated SDKs** — `backend/openapi.json` `info.version`, the
   generated Python SDK (`sdks/python/pyproject.toml`,
   `sdks/python/.openapi-python-client.yaml`), and the generated TypeScript SDK.
6. **CHANGELOG + docs** — a `## [X.Y.Z]` section in `CHANGELOG.md`, any
   version references in the docs, and the `version` in `docs-contract.json`.
7. **Installer default** — `scripts/install.sh` checks out the tag from GitHub's
   latest stable release and pins its images to `GEOLENS_VERSION=X.Y.Z`.
   A tag alone does not make a version the default.
8. **Demo build** — the public demo VM is pinned to a released image tag.
9. **Helm chart** — the community chart in
   [geolens-deployments](https://github.com/geolens-io/geolens-deployments)
   defaults its `appVersion` / image tags to `X.Y.Z`. It lives in a sibling
   repository, so it trails the tag by one manual bump PR rather than being
   enforced by this repo's CI.

## Gates that enforce coherence

These run in CI and do not require manual checking:

- **Source coherence** — `make version-check` (which runs
  `scripts/check_version_coherence.py`) asserts that every in-tree version site
  agrees with the canonical `backend/pyproject.toml` version, including the five
  lockfiles that embed the package's own version (`backend/uv.lock`,
  `mcp/uv.lock`, and the root/`frontend`/`sdks/typescript` `package-lock.json`).
  The companion writer, `scripts/bump_version.py`, stamps the same set of sites,
  so no lockfile needs a hand edit at release time.
- **Published coherence** — `.github/workflows/verify-published.yml` runs after
  a release and confirms, in a clean container, that PyPI `geolens`,
  `geolens-cli` and `geolens-mcp` install at the tagged version (the MCP
  server is imported as a smoke check), that npm `@geolens/sdk` and the GHCR
  images `geolens-api`, `geolens-frontend` and `geolens-backup` are present, and
  that the GitHub Release exists (with bounded retry for registry lag). It does
  not pull `geolens-worker` or query the MCP Registry entry.

## Reviewing production images

Before tagging, review the [dependency audit](.github/workflows/dep-audit.yml)
for the built database and both platforms of TiTiler and Valkey. Fixable
Critical findings block all three services. Fixable High findings also block
the database and Valkey. Review TiTiler's High findings before release and
resolve those that apply or record a maintainer's decision with an owner
and review date.

TiTiler 2.5.1 ships Wolfi `openssl-4.0-libssl` and `openssl-4.0-libcrypto`
4.0.3-r8. [OpenSSL's advisories](https://openssl-library.org/news/vulnerabilities-4.0/)
for CVE-2026-107494 and CVE-2026-124709 concern QUIC. The Compose service uses
Uvicorn over HTTP and does not enable QUIC for GDAL reads. Both findings stay
in the report. The release maintainer should recheck by 2026-12-21 or at the
next TiTiler update, whichever comes first. Look for 4.0.4-r0 or later on both
platforms and verify tile rendering before updating both Compose files.

## Cutting a release

A release is triggered by pushing the `vX.Y.Z` tag at a merged, version-bumped
commit:

1. Merge a release-prep change that bumps the canonical version, adds the
   `## [X.Y.Z]` CHANGELOG section, and regenerates OpenAPI + SDKs. Wait for green
   CI (`make version-check` is part of it).
2. Tag the merge commit `vX.Y.Z`. The tag auto-builds the GitHub Release and the
   GHCR images, and triggers the PyPI/npm publishes.
3. Once the Release job publishes a GA tag as the latest release, it dispatches
   a `geolens-release` event to `geolens-io/getgeolens.com`, which opens a PR
   syncing the vendored docs contract, OpenAPI snapshot, and installer, and
   starts the marketplace image rebuild in `geolens-io/geolens-deploy` (see
   `.github/workflows/release.yml`'s "Notify downstream targets of the
   release" step). A target whose token isn't configured is skipped with a
   notice. One whose token can't be made, or whose dispatch is refused, logs a
   warning and marks that step failed. Either way the release still publishes.
4. SDK, CLI and MCP server publishes (including the MCP Registry entry) pause
   for one-click approval before they ship; image and release builds do not.
5. `verify-published.yml` runs after the publishes complete and checks the
   surfaces it can pull, as described above. It doesn't cover `geolens-worker`
   or the MCP Registry entry.

The maintainer owns the tag cut and the publish approval. This document does not
auto-publish or announce anything.

## Release notes and credits

`CHANGELOG.md` is the source of truth for release notes: the release workflow
extracts the `## [X.Y.Z]` section verbatim as the GitHub Release body. Entries
are written for operators — what changed and why it matters — not as a PR list.

Credits:

- A change contributed from outside the maintainer team is credited in its
  CHANGELOG entry: `(thanks @user, #123)`.
- The release workflow appends GitHub's auto-generated **New Contributors**
  section and the **Full Changelog** compare link below the curated notes.
- Security reporters are credited in the release notes of the fix, per the
  [security policy](.github/SECURITY.md), unless they prefer anonymity.

## Hotfixes and backports

Only the latest release line is patched (see the
[security policy](.github/SECURITY.md)), and fixes normally ship from `main` as
the next `X.Y.(Z+1)`. There are no standing release branches. If `main` has
moved past what should ship — unreleased breaking work on top of the current
release — and that release needs an urgent fix:

1. Cut `release/X.Y` from the existing `vX.Y.Z` tag.
2. Cherry-pick the fix commit(s) onto it.
3. Run the release-prep step there (version bump + CHANGELOG section) and tag
   `vX.Y.(Z+1)` from that branch — the tag pipeline behaves identically.
4. Delete the branch after the release. Release branches are on-demand and
   short-lived, never maintained in parallel.
