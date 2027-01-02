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
- **Release tags** must match the canonical version. A prerelease such as
  `vX.Y.Z-rc.1` uses the `X.Y.Z` version and changelog section. It gets its
  own image tags and GitHub prerelease. Only a GA tag starts package publishing
  or updates the major, minor and `latest` image aliases.
- **Images** are built once. Trivy and the SBOM jobs use the amd64 and arm64
  manifest digests from each index. Prod Compose Smoke boots the checked
  indexes by digest. Production uses the API image for migrations and workers.
  The Release workflow checks that the tag still points to the tested commit,
  publishes the numbered image tags and attaches `image-digests.json` to the
  GitHub Release. Only the newest stable release can advance the aliases.
- **Package verification** runs separately for each successful upload.
  `verify-published.yml` installs the exact package in a clean container or
  checks its MCP Registry entry. The Release workflow uses the same verifier
  to check GitHub and the public images. Its summary lists what that run
  checked and what remains unverified.

## Reviewing production images

Before tagging, review the [dependency audit](.github/workflows/dep-audit.yml)
for the built database and both platforms of TiTiler and Valkey. Fixable
Critical findings block all three services. Fixable High findings also block
the database and Valkey. Review TiTiler's High findings before release and
resolve those that apply or record a maintainer's decision with an owner
and review date.

TiTiler 2.5.1 ships Wolfi glibc 2.44-r30 and OpenSSL 4.0.3-r8, which leaves
four High findings in the report. The maintainer, Ian Shiland, accepts them
for the Compose service as shipped.

- CVE-2026-136270 (glibc) needs control of a setuid program's environment. The
  image has no setuid programs and runs as `nonroot`. Compose drops all
  capabilities and sets `no-new-privileges`.
- CVE-2026-146838 (glibc) needs text converted to the CP1255 or CP1258
  character set. The image has neither converter and only the `C.utf8` locale.
- CVE-2026-107494 and CVE-2026-124709 (OpenSSL) [concern
  QUIC](https://openssl-library.org/news/vulnerabilities-4.0/). The service
  uses Uvicorn over HTTP and doesn't enable QUIC for GDAL reads.

Review this by 2027-01-16, or sooner if TiTiler publishes a new image or the
service's setup changes. The packages come from TiTiler's pinned base image, so
only a release on a newer base clears them. Look for glibc 2.44-r34 and OpenSSL
4.0.4-r0 or later on both platforms, and verify tile rendering before updating
both Compose files.

## Cutting a release

A release is triggered by pushing the `vX.Y.Z` tag at a merged, version-bumped
commit:

1. Merge a release-prep change that bumps the canonical version, adds the
   `## [X.Y.Z]` CHANGELOG section, and regenerates OpenAPI + SDKs. Wait for green
   CI (`make version-check` is part of it).
2. Tag the tested commit on `main` as `vX.Y.Z`. This starts the image build
   and queues the package approvals. Wait for Release to succeed before
   approving packages.
3. For the latest stable release, [Release](.github/workflows/release.yml)
   sends `geolens-release` to `geolens-io/getgeolens.com` for the site sync
   and `geolens-io/geolens-examples` for the client pin update. It also starts
   `image-rebuild.yml` in `geolens-io/geolens-deploy` for marketplace images.
   Check the **Release dispatches** summary for skipped or failed targets.
   Review the newsletter status there too. With Buttondown configured, the
   workflow schedules a short release email for delivery in 24 hours. It sends
   one for each `X.Y.0` release and for any release with a bullet under a
   heading that is exactly `### Security`. The paragraphs above the first `###` heading of the CHANGELOG section
   are that email, cut at 200 words. Lead with what is new, then what to do
   before upgrading. A security release says so in its first sentence.
   A missing token skips a target. Token creation or dispatch failures warn
   and fail the notification step. The release stays published.
4. SDK, CLI and MCP server publishes (including the MCP Registry entry) pause
   for one-click approval before they ship; image and release builds do not.
5. Check each publisher's verification summary. To check the public bundle
   after all approvals, run `gh workflow run verify-published.yml -f version=vX.Y.Z`.
   With no version, the workflow resolves GitHub's latest stable release once.
   The workflow pulls the API, frontend and backup images without GHCR
   credentials. The standalone worker image has its own platform scans and SBOMs.
   A missing `image-digests.json` fails this check except for versions through
   `v1.37.0` published before December 13, 2026 UTC. For those releases the
   summary reports which images pulled and marks their digests unverified.

## Checking downstream updates

Run `gh release view --json tagName` in the GeoLens checkout to confirm the
latest stable release is `vX.Y.Z`. A version bump on `main` can precede publication.

Check the **Release dispatches** summary before looking for downstream PRs.
If the site dispatch was skipped or failed, run
`gh workflow run release-sync.yml -f version=vX.Y.Z` from `getgeolens.com`
with the confirmed tag. Review the sync PR if the workflow found changes
to the docs contract, OpenAPI snapshot, installer or CLI schemas. Once the
site updates, check that
`https://getgeolens.com/docs-contract.json` reports version `X.Y.Z` and that
`https://getgeolens.com/install.sh` matches `scripts/install.sh` at `vX.Y.Z`
byte for byte.

If the examples dispatch was skipped or failed, the daily pin check only
warns about drift. To retry that dispatch alone, use an account with
Contents write access to `geolens-io/geolens-examples`. Replace `vX.Y.Z`
with the confirmed tag.

```sh
tag=vX.Y.Z
gh api repos/geolens-io/geolens-examples/dispatches \
  -f event_type=geolens-release -f "client_payload[version]=${tag:?}"
```

Check the examples dispatch run. When it bumps pins, find the
`chore/pins-auto` PR. If the workflow opened an issue instead, open the PR
from the linked branch before editing it. The workflow polls for up to
30 minutes for PyPI to serve `geolens`, `geolens-cli` and
`geolens-mcp` at `X.Y.Z`, npm to serve `@geolens/sdk` at that version and
`https://demo.getgeolens.com/api/health` to report the same `version`.

Once all four packages and the demo match, check **Verify examples** on
the PR's final commit. If the wait timed out or the last three-engine run
covered an earlier commit, run `gh workflow run verify.yml --ref chore/pins-auto`
from the examples checkout. Confirm that Chromium, Firefox and WebKit
passed on that SHA before merging. Ordinary PR runs cover Chromium only.

## Retrying verification

If a scan, inventory or attestation fails, choose **Re-run failed jobs** in
Publish Images. This reuses the staged digests. A rebuild requires fresh
checks and smoke. Once published, a version can't take different digests.
Ship changed images under a new version.

If promotion, release creation or an asset upload fails, choose **Re-run all
jobs** in Release. The workflow compares existing numbered tags with the
original smoke results and stops on a mismatch or a lookup error. It publishes
only missing numbered tags and finishes a matching draft in place.

Once a newer stable release exists, the retry can only fill in missing assets
on an already published release. Its digest record and numbered tags must
still match. The retry leaves image tags and GitHub's latest release alone
and skips downstream notifications. An older draft stays unpublished.
The stable release also supersedes release candidates for the same version.

If a draft for the tag lacks `image-digests.json`, promotion stops again on
retry. Inspect the draft and check the Release logs to see where publishing
stopped. The original Publish Images run holds the smoke evidence.

To smoke the images currently served for a published version, run
`gh workflow run prod-smoke.yml --ref main -f version=vX.Y.Z`. You can also
pass a major or minor alias such as `1` or `1.37`, or `latest`. The log lists
the indexes and both platform digests. A manual smoke never publishes.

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

Only the latest release line receives fixes (see the
[security policy](.github/SECURITY.md)). Prepare an urgent patch on `main`
through the usual merge queue. If unreleased changes would make that patch
unsafe, revert them through reviewed PRs before preparing the release.
CI and CodeQL must pass for the exact commit on `main` or its merge queue.
A fresh cherry-pick on a release branch cannot satisfy those checks.
