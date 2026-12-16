# PostgreSQL 18 with PostGIS and the PGDG pgvector package.
#
# Based on 18-3.6 (Debian trixie, GEOS 3.13 / PROJ 9.6; measured 1.5–2.3× over
# the older GEOS 3.9 on ST_Union/ST_Buffer/ST_MakeValid analysis paths). Moving
# an existing pgdata volume across a PostgreSQL major version needs pg_upgrade
# or dump/restore — see RUNBOOK.md.
#
# The --platform=linux/amd64 pin is required: postgis/postgis:18-3.6 only
# publishes an amd64 manifest (no arm64 variant), so arm64 hosts run this under
# emulation.
#
# Expected build/runtime warnings (NOT bugs):
#   - WARN: FromPlatformFlagConstDisallowed: FROM --platform flag should not use
#     a constant value "linux/amd64" (line below).
#   - "The requested image's platform (linux/amd64) does not match the detected
#     host platform (linux/arm64/v8)" on Apple Silicon — Rosetta/QEMU emulation,
#     functional, slightly degraded postgres performance, acceptable for dev.
#
# NOTE: Trivy DS-0002 ("no non-root USER") is accepted for this image (see the
# scoped entry + rationale in .trivyignore.yaml). The official postgis/postgres
# entrypoint runs as root only to initdb/chown on first boot, then drops to the
# unprivileged `postgres` user via setpriv for the server process.
FROM --platform=linux/amd64 postgis/postgis:18-3.6@sha256:4a43e3c3e5d55b9208240fc71db543b79c638766280c625a425bd0a2390989c4

# PGDG can offer newer extension scripts while holding back their native
# library. Upgrade the pair only with the digest-pinned PostGIS base.
# The base still ships an older PostgreSQL minor, so the server comes from this
# upgrade. The floor fails a build that would install an older server, and
# raising it changes this layer, so a cached build of it can't be reused.
RUN postgis="postgresql-${PG_MAJOR}-postgis-${POSTGIS_MAJOR}" && \
    apt-get update && \
    apt-mark hold "$postgis" "$postgis-scripts" && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends postgresql-18-pgvector && \
    server="$(dpkg-query -W -f='${Version}' "postgresql-$PG_MAJOR")" && \
    { dpkg --compare-versions "$server" ge 18.7 || \
      { echo "PostgreSQL $server is older than 18.7; refresh the package mirror" >&2; exit 1; }; } && \
    test "$(dpkg-query -W -f='${Version}' "$postgis")" = "$POSTGIS_VERSION" && \
    test "$(dpkg-query -W -f='${Version}' "$postgis-scripts")" = "$POSTGIS_VERSION" && \
    apt-mark unhold "$postgis" "$postgis-scripts" && \
    rm -rf /var/lib/apt/lists/*

# Use Debian's maintained setpriv for the entrypoint's single privilege drop.
# Fail the build if the upstream script changes how it starts postgres.
RUN drop='setpriv --reuid=postgres --regid=postgres --init-groups' && \
    entrypoint=/usr/local/bin/docker-entrypoint.sh && \
    grep -Fq 'exec gosu postgres "$BASH_SOURCE" "$@"' "$entrypoint" && \
    sed -i "s/exec gosu postgres /exec $drop /" "$entrypoint" && \
    rm /usr/local/bin/gosu && \
    test "$($drop id -un)" = postgres
