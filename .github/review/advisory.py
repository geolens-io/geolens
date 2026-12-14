"""Prepare a pinned advisory review and publish verified structured results."""

import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from github_api import api, sha

SENSITIVE = (
    ".github/workflows/",
    ".github/review/",
    "backend/alembic/",
    "backend/app/platform/",
    "backend/app/core/",
    "backend/app/modules/auth/",
    "backend/app/modules/embed_tokens/",
    "backend/app/modules/catalog/authorization.py",
    "backend/app/modules/catalog/records/",
    "backend/app/modules/catalog/write_recheck.py",
    "backend/app/modules/catalog/group_",
    "backend/app/processing/ingest/",
    "backend/app/processing/raster/",
)


class Skip(Exception):
    """A visible advisory skip, never an approval."""


def model(files, override):
    if override:
        if not re.fullmatch("[a-zA-Z0-9._-]+", override):
            raise ValueError("invalid CLAUDE_REVIEW_MODEL")
        return override
    for file in files:
        for path in (file["filename"], file.get("previous_filename", "")):
            if (
                path.startswith(SENSITIVE)
                or re.fullmatch(r"docker-compose[^/]*\.ya?ml", path)
                or (
                    path.startswith("backend/app/")
                    and re.search(r"(sharing|access|permissions)", path)
                )
            ):
                return "claude-opus-5-5"
    size = sum(f["additions"] + f["deletions"] for f in files)
    return "claude-opus-5-5" if size > 800 else "claude-sonnet-5-5"


def current(pr):
    live = api(f"pulls/{pr['number']}")
    if (
        live["state"] != "open"
        or any(live[side]["sha"] != pr[side]["sha"] for side in ("base", "head"))
        or live["base"]["ref"] != pr["base"]["ref"]
        or live["draft"] != pr["draft"]
    ):
        raise Skip("PR changed or closed")
    return live


def marker(head):
    return f"<!-- claude-review {head} -->"


def request(event, labelled):
    pr = event["pull_request"]
    if labelled:
        if (
            event["label"]["name"] != "claude-review"
            or event["sender"]["type"] != "User"
        ):
            raise Skip("label requires a human request")
    elif (
        pr["draft"]
        or pr["user"]["type"] == "Bot"
        or pr["head"]["repo"]["id"] != event["repository"]["id"]
    ):
        raise Skip("automatic review requires a same-repository, non-draft human PR")
    # A triage-only labeller must not consume the shared reservation.
    if labelled:
        permission = api(f"collaborators/{event['sender']['login']}/permission")
        if permission["permission"] not in {"admin", "write"}:
            raise Skip("labeller needs write access")
    head = sha(pr["head"]["sha"])
    comments = api(f"issues/{pr['number']}/comments?per_page=100", pages=True)
    previous = max(
        (
            c["id"]
            for c in comments
            if c["user"]["login"] == "github-actions[bot]"
            and c["body"].startswith(marker(head))
        ),
        default=0,
    )
    if previous:
        if labelled:
            for comment in comments:
                if (
                    comment["id"] > previous
                    and comment["user"]["id"] == event["sender"]["id"]
                    and re.fullmatch(
                        rf"/claude-review {head} \S[^\r\n]*", comment["body"].strip()
                    )
                ):
                    return f"Requested again in [this comment]({comment['html_url']})."
        raise Skip(
            "already requested for this head, a new label request needs a reason"
        )
    return "Requested by label." if labelled else "Requested automatically."


def changed_lines(file):
    line = None
    added = set()
    removed = 0
    for part in file.get("patch", "").split("\n"):
        hunk = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", part)
        if hunk:
            line = int(hunk[1])
        elif line is not None:
            if part.startswith("+"):
                added.add(line)
            if part.startswith((" ", "+")):
                line += 1
            elif part.startswith("-"):
                removed += 1
    if len(added) != file["additions"] or removed != file["deletions"]:
        raise Skip("diff unavailable or truncated")
    return added


def prepare(event, labelled):
    pr = event["pull_request"]
    reason = request(event, labelled)
    base, head = sha(pr["base"]["sha"]), sha(pr["head"]["sha"])
    comparison = api(f"compare/{base}...{head}?per_page=1")
    live = current(pr)
    files = comparison.get("files")
    if (
        not files
        or len(files) != live["changed_files"]
        or not any(f.get("patch") for f in files)
        or any(
            sum(f[field] for f in files) != live[field]
            for field in ("additions", "deletions")
        )
    ):
        raise Skip("diff empty or incomplete")
    for file in files:
        changed_lines(file)
    context = {
        "base": base,
        "head": head,
        "title": live["title"],
        "body": live["body"] if labelled else None,
        "files": [
            {
                key: f[key]
                for key in (
                    "filename",
                    "previous_filename",
                    "status",
                    "patch",
                    "additions",
                    "deletions",
                )
                if key in f
            }
            for f in files
        ],
    }
    selected = model(files, os.getenv("MODEL_OVERRIDE"))
    Path("pr-context").mkdir()
    Path("pr-context/review.json").write_text(json.dumps(context, ensure_ascii=False))
    run = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    banner = f"{marker(head)}\nAdvisory review of {head} with `{selected}`. {reason} [Run log]({run})"
    current(pr)
    comment = api(
        f"issues/{pr['number']}/comments",
        data={"body": banner + "\n\nRequested. No verdict yet."},
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"model={selected}\ncomment={int(comment['id'])}", file=out)


def clean(value):
    return " ".join(value.split()).replace("@", "@\u200b")


def publish(pr, result, files, comment):
    if not result:
        raise Skip(
            "no structured result, check the run for errors or budget exhaustion"
        )
    output = json.loads(result)
    if not isinstance(output["findings"], list):
        raise ValueError("expected a list of findings")
    for key in ("GH_TOKEN", "OAUTH_TOKEN"):
        if os.environ[key] in json.dumps(output, ensure_ascii=False):
            raise ValueError("workflow token in output")
    allowed = {file["filename"]: changed_lines(file) for file in files}
    counts = Counter()
    comments = []
    for item in output["findings"]:
        path, line, severity = item["path"], item["line"], item["severity"]
        if (
            severity not in ("P1", "P2", "P3")
            or type(line) is not int
            or line not in allowed.get(path, set())
            or not item["body"].strip()
        ):
            raise ValueError("invalid review finding")
        counts[severity] += 1
        comments.append(
            {
                "path": path,
                "line": line,
                "side": "RIGHT",
                "body": f"{severity} {clean(item['body'])}",
            }
        )
    head = sha(pr["head"]["sha"])
    if comments:
        current(pr)
        api(
            f"pulls/{pr['number']}/reviews",
            data={
                "commit_id": head,
                "event": "COMMENT",
                "comments": comments,
                "body": f"Advisory findings at {head}.",
            },
        )
    status = (
        "Findings " + " ".join(f"{p}={counts[p]}" for p in ("P1", "P2", "P3"))
        if comments
        else "Clean"
    )
    body = comment["body"].partition("\n\n")[0] + f"\n\n{status} at {head}."
    for key, title in (
        ("checked_not_raised", "Checked and not raised"),
        ("considered_dropped", "Considered and dropped"),
    ):
        if output.get(key):
            body += f"\n\n**{title}**\n" + "\n".join(
                "- " + clean(s)[:200] for s in output[key][:8]
            )
    current(pr)
    api(f"issues/comments/{int(comment['id'])}", data={"body": body}, method="PATCH")


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if sys.argv[1] == "prepare":
        if os.environ["REVIEW_ENABLED"] != "true":
            raise Skip("review disabled")
        prepare(event, os.environ["GITHUB_EVENT_NAME"] == "pull_request_target")
    else:
        pr = event["pull_request"]
        comment = api(f"issues/comments/{int(os.environ['COMMENT_ID'])}")
        files = json.loads(Path("pr-context/review.json").read_text())["files"]
        publish(pr, os.environ["RESULT"], files, comment)


if __name__ == "__main__":
    try:
        main()
    except Skip as exc:
        print(f"::notice::Advisory review skipped — {exc}")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as out:
            print(f"Advisory review skipped — {exc}", file=out)
