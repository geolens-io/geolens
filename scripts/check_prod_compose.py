"""Check a production profile rendered by docker compose config --format json."""

import json
import sys

PROFILE_SERVICES = {
    "default": set(),
    "cache": {"valkey"},
    "cloud-dev": {"valkey", "minio", "minio-setup"},
}
BASE = {"api", "worker", "db", "titiler", "frontend", "migrate", "backup"}
INIT_CAPS = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"}


def check(profile, services):
    name = f"docker-compose.prod.yml ({profile})"
    expected = BASE | PROFILE_SERVICES[profile]
    if expected != services.keys():
        sys.exit(
            f"{name} unexpected or missing services: {sorted(expected ^ services.keys())}"
        )
    for service, config in services.items():
        label = f"{name} {service}"
        if "no-new-privileges=true" not in config.get("security_opt", []):
            sys.exit(f"{label} requires no-new-privileges")
        if config.get("privileged") or "ALL" not in config.get("cap_drop", []):
            sys.exit(f"{label} must drop all capabilities and run unprivileged")
        allowed = (
            INIT_CAPS
            if service in {"api", "worker", "db", "migrate", "backup"}
            else set()
        )
        if service in {"api", "worker", "migrate", "backup"}:
            # Docker's init stays root in api, worker and backup and signals the app
            # user's process on stop. migrate shares their capability list.
            allowed = allowed | {"KILL"}
        if set(config.get("cap_add", [])) != allowed:
            sys.exit(f"{label} requires cap_add {sorted(allowed)}")
        if service in {
            "api",
            "worker",
            "migrate",
            "titiler",
            "frontend",
            "backup",
        } and not config.get("read_only"):
            sys.exit(f"{label} requires read_only")
    print(f"{name} checked {', '.join(sorted(services))}")


if __name__ == "__main__":
    check(sys.argv[1], json.load(sys.stdin)["services"])
