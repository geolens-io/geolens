"""GeoLens backend."""

import contextlib
import os

# A Prometheus metric opens its file in this folder when it is created, which
# most metric modules do at import. The API entrypoint creates the folder too,
# but a one-off command in the API container can replace the entrypoint.
if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
    # A folder that can't be created fails where a metric needs it.
    with contextlib.suppress(OSError):
        os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)
