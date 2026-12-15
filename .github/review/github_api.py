"""GitHub API calls for the review workflows, with explicit pagination."""

import json
import os
import re
import subprocess


def sha(value):
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("expected full commit SHA")
    return value


def api(path, *, data=None, pages=False, method="POST"):
    endpoint = (
        path if path == "graphql" else f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    )
    args = ["gh", "api", endpoint]
    if pages:
        args.extend(["--paginate", "--slurp"])
    if data is not None:
        args.extend(["--method", method, "--input", "-"])
    output = subprocess.check_output(
        args, input=json.dumps(data).encode() if data is not None else None, timeout=90
    )
    result = json.loads(output)
    if pages:
        return [item for page in result for item in page]
    return result
