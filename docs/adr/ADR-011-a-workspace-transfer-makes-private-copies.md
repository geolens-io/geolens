# ADR-011: A workspace transfer makes private copies

**Status:** accepted. **Scope:** how an administrator moves catalog content
(datasets with their rows and files, maps, stories, collections and
relationships) from one GeoLens server to another, and what the copies are
on arrival.

## Context

Teams move content between servers, for example from a trial server to the
one they keep, or from staging to production. GeoLens has two ways to move
content today, and neither can carry a whole catalog.

The publish manifest describes datasets and maps that a desktop app
publishes again and again under stable keys (ADR-009, ADR-010). People write
it by hand, and it has no place for relationships, dashboards, stories,
mosaics, 3D tilesets or point clouds. The public API can export and import
each item, but separate requests can't share one database snapshot, its
GeoParquet export drops the feature id `gid`, and its file importers number
rows again.

Renumbering rows breaks data silently. A child table that stores its
parent's `gid` links to the parent only through that number, and a
relationship's target column defaults to `gid`. The database enforces none
of these links, so a copy with new numbers attaches children to the wrong
parents and reports no error.

## Decision

A workspace transfer has its own administrator routes, worker jobs and
package format. It doesn't extend the publish manifest or go through the
public API. The server reads and writes the package one file at a time and
never reads the package itself as an archive. A 3D tileset inside it is
still a ZIP, which the server unpacks after its upload checks.

- Feature ids are kept. Each imported table is new, so its rows go in with
  their source `gid`, and the id sequence continues after the higher of the
  highest `gid` and the source sequence's last value. Columns that hold a
  parent's `gid`, and filters that name one, stay correct. The exception is
  a registered view or foreign table that can repeat ids: its copy is
  numbered again, and a relationship that targets its `gid` is left out.
  The plan and the report both say so.
- Import always makes new copies. It never updates, links to or replaces
  content already on the server. Importing the same package again makes a
  second set only when the administrator asks for one.
- Everything arrives private, as a draft and unpublished, and no sharing is
  written, even for groups that were mapped. The visibility, status, groups
  and roles each item had are kept with the import and shown in its report.
  An administrator applies them later through the normal sharing routes,
  which run every usual check.
- Collections and map icons can't be private, because anyone can read them.
  An imported collection waits until its sharing is applied, and the import
  stops until an administrator confirms the icons its layers use.

## Consequences

Apart from the map icons an administrator confirmed, which are public as
soon as they arrive, an import never changes what anyone can see. Until
someone applies their sharing, only their new owners and administrators can
read the copies. The copies sit beside the originals. The package records
each object's earlier ids, each with an opaque id of the workspace it came
from, so a later transfer can say which copies already exist.

The transfer has its own format version, separate from the manifest's. An
importer reads every minor version of its own major, lists the fields a
newer minor adds, and refuses a newer major before any upload. A minor
version may only add optional fields, so a role, dataset kind or path it adds
is refused by an older importer.

Because ids are kept, the importer always creates new tables. It can't add
rows to a table that already has some.

## Rejected

Extending the publish manifest: it is a declarative file with ownership
rules for repeated publishing, and a transfer is neither.

Remapping `gid` with an old-to-new map and rewriting child columns: it
changes user data, reaches only the columns someone declared as a
relationship, and misses ids held anywhere else.

Merging into existing content: it needs rules for three-way conflicts.

Storing group grants on private copies and leaving them dormant: a private
item with group grants becomes restricted, so an unrelated save could open
it to those groups.
