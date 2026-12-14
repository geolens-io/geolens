"""Prepare a pinned advisory review and publish verified structured results."""

import hashlib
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
        # A queued label request can outlast the draft it was authorized for.
        or (live["draft"] and not pr["draft"])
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


def load_previous_blobs(comparison):
    # A changed binary can also have zero line counts and no patch.
    renames = [
        file
        for file in comparison["files"]
        if file.get("status") == "renamed" and not file.get("patch")
    ]
    if not renames:
        return
    try:
        tree_sha = sha(comparison["merge_base_commit"]["commit"]["tree"]["sha"])
    except (KeyError, TypeError, ValueError) as exc:
        raise Skip("missing merge base tree") from exc
    tree = api(f"git/trees/{tree_sha}?recursive=1")
    if tree.get("truncated") is not False:
        raise Skip("incomplete merge base tree")
    blobs = {
        entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"
    }
    for file in renames:
        file["previous_blob_sha"] = blobs.get(file.get("previous_filename"))


def changed_lines(file):
    old = new = None
    lines = {"LEFT": set(), "RIGHT": set()}
    if not file.get("patch"):
        if (
            file.get("status") == "renamed"
            and file.get("changes") == file["additions"] == file["deletions"] == 0
            and file.get("previous_blob_sha")
            and sha(file["previous_blob_sha"]) == file.get("sha")
        ):
            return lines
        raise Skip("missing patch for an unverified change")
    for part in file["patch"].split("\n"):
        hunk = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", part)
        if hunk:
            old, new = int(hunk[1]), int(hunk[2])
        elif old is not None:
            if part.startswith("-"):
                lines["LEFT"].add(old)
            elif part.startswith("+"):
                lines["RIGHT"].add(new)
            if part.startswith((" ", "-")):
                old += 1
            if part.startswith((" ", "+")):
                new += 1
    if (
        len(lines["RIGHT"]) != file["additions"]
        or len(lines["LEFT"]) != file["deletions"]
        or not any(lines.values())
    ):
        raise Skip("diff unavailable, empty or truncated")
    return lines


def review_pages(files):
    """Split only at line boundaries and keep each read within the tool budget."""
    pages = {}
    lines = []
    size = 0

    def finish():
        if len(pages) >= 32:
            raise Skip("diff exceeds 32 review pages")
        text = "".join(lines)
        page_id = hashlib.sha256(f"{len(pages)}:{text}".encode()).hexdigest()[:12]
        pages[page_id] = text + f"Page ID: {page_id}\n"

    for file in files:
        changed_lines(file)
        if len(file["filename"]) > 512:
            raise Skip("path too long for an inline finding")
        header = "File " + json.dumps(
            {
                k: file[k]
                for k in ("filename", "previous_filename", "status")
                if k in file
            },
            ensure_ascii=False,
        )
        for part in (header, *(file.get("patch") or "").split("\n")):
            length = len(part.encode())
            if length > 1800:
                raise Skip("diff line too long for review")
            if len(lines) >= 400 or size + length + 1 > 16_000:
                finish()
                lines = []
                size = 0
            lines.append(part + "\n")
            size += length + 1
    if lines:
        finish()
    return pages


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
    load_previous_blobs(comparison)
    pages = review_pages(files)
    context = {
        "base": base,
        "head": head,
        "title": live["title"],
        "body_excerpt": (live["body"] or "")[:1000] if labelled else None,
        "pages": len(pages),
    }
    selected = model(files, os.getenv("MODEL_OVERRIDE"))
    Path("pr-context").mkdir()
    for index, text in enumerate(pages.values(), 1):
        Path(f"pr-context/{index:02}.diff").write_text(text)
    Path("pr-context/metadata.json").write_text(
        json.dumps(context, ensure_ascii=False, indent=2)
    )
    Path(os.environ["RUNNER_TEMP"], "review-files.json").write_text(json.dumps(files))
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
        raise TypeError("expected a list of findings")
    for key in ("GH_TOKEN", "OAUTH_TOKEN"):
        if os.environ[key] in json.dumps(output, ensure_ascii=False):
            raise ValueError("workflow token in output")
    if output.get("pages_read") != list(review_pages(files)):
        raise Skip("review did not account for every diff page")
    allowed = {file["filename"]: changed_lines(file) for file in files}
    counts = Counter()
    comments = []
    for item in output["findings"]:
        path, line, side, severity = (
            item["path"],
            item["line"],
            item["side"],
            item["severity"],
        )
        if (
            severity not in ("P1", "P2", "P3")
            or type(line) is not int
            or line not in allowed.get(path, {}).get(side, set())
            or not item["body"].strip()
        ):
            raise ValueError("invalid review finding")
        counts[severity] += 1
        comments.append(
            {
                "path": path,
                "line": line,
                "side": side,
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
        files = json.loads(
            Path(os.environ["RUNNER_TEMP"], "review-files.json").read_text()
        )
        publish(pr, os.environ["RESULT"], files, comment)


if __name__ == "__main__":
    try:
        main()
    except Skip as exc:
        print(f"::notice::Advisory review skipped — {exc}")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as out:
            print(f"Advisory review skipped — {exc}", file=out)
