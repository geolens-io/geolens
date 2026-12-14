"""Replay independent approvals from GitHub, without executing a proposed tree."""

import json
import os
import sys
from pathlib import Path

from github_api import api, sha


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify_check(pr, commits, head, covered, app_id):
    skipped = covered == "dependabot-skip"
    checked = head if skipped else sha(covered)
    if checked != head:
        require(
            any(c["sha"] == checked for c in commits), "review predates this branch"
        )
        comparison = api(f"compare/{checked}...{head}?per_page=1")
        require(comparison["status"] == "ahead", "unrelated prior review")
    checks = api(f"commits/{checked}/check-runs?check_name=CodeRabbit&app_id={app_id}")
    require(
        checks.get("total_count") == len(checks.get("check_runs") or []) == 1,
        "missing or ambiguous check",
    )
    run = checks["check_runs"][0]
    require(
        run["name"] == "CodeRabbit"
        and run["app"]["id"] == app_id
        and run["head_sha"] == checked
        and run["status"] == "completed",
        "unexpected check identity",
    )
    links = run.get("pull_requests") or []
    require(len(links) == 1, "missing or ambiguous PR association")
    link = links[0]
    base = link.get("base") or {}
    require(
        link.get("number") == pr["number"]
        and (link.get("head") or {}).get("sha") in (checked, head)
        and base.get("ref") == pr["base"]["ref"]
        and base.get("sha") == pr["base"]["sha"]
        and (base.get("repo") or {}).get("id") == pr["base"]["repo"]["id"],
        "check association differs from this PR or base",
    )
    if skipped:
        require(
            pr["user"]["login"] == "dependabot[bot]"
            and pr["user"]["type"] == "Bot"
            and run["conclusion"] == "skipped"
            and "author ignored by configuration" in run["output"]["title"],
            "unconfirmed skip",
        )
    else:
        require(run["conclusion"] == "success", "check did not succeed")
    return run["id"]


def select_approval(endpoint, pr, reviewers, merge_base, head):
    reviews = api(f"{endpoint}/reviews?per_page=100", pages=True)
    decisions = [
        review
        for review in reviews
        if review["user"]["id"] in reviewers
        and review["user"]["id"] != pr["user"]["id"]
        and review["user"]["login"] not in {"github-actions[bot]", "coderabbitai[bot]"}
        and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
    ]
    require(decisions, "missing independent review")
    approval = decisions[-1]
    require(
        approval["state"] == "APPROVED" and approval["commit_id"] == head,
        "no current approval",
    )
    prefix = f"GeoLens review v1 base={merge_base} head={head} coderabbit="
    record = (approval["body"] or "").partition("\n")[0].strip()
    require(record.startswith(prefix), "expected review record for this base and head")
    return approval["id"], approval["user"]["id"], record[len(prefix) :]


def validate(number, base, head, reviewers, app_id):
    endpoint = f"pulls/{int(number)}"
    pr = api(endpoint)
    require(
        pr["state"] == "open"
        and not pr["draft"]
        and pr["base"]["ref"] == "main"
        and pr["head"]["sha"] == sha(head)
        and pr["base"]["sha"] == sha(base),
        "PR is closed, a draft or has moved",
    )
    merge_base = sha(
        api(f"compare/{base}...{head}?per_page=1")["merge_base_commit"]["sha"]
    )
    selected = select_approval(endpoint, pr, reviewers, merge_base, head)
    review_id, reviewer_id, covered = selected
    commits = api(f"{endpoint}/commits?per_page=100", pages=True)
    require(
        len(commits) == pr["commits"] and commits[-1]["sha"] == head,
        "incomplete commit list",
    )
    require(
        all(
            (commit[role] or {}).get("id") != reviewer_id
            for commit in commits
            for role in ("author", "committer")
        ),
        "reviewer contributed to this PR",
    )
    check = verify_check(pr, commits, head, covered, app_id)
    current = api(endpoint)
    require(
        current["state"] == "open"
        and not current["draft"]
        and current["head"]["sha"] == head
        and current["base"]["sha"] == base
        and current["base"]["ref"] == "main",
        "PR moved during review validation",
    )
    require(
        select_approval(endpoint, current, reviewers, merge_base, head) == selected,
        "approval changed during review validation",
    )
    return {
        "pr": number,
        "base": merge_base,
        "head": head,
        "review": review_id,
        "reviewer_id": reviewer_id,
        "coderabbit": covered,
        "check": check,
    }


QUEUE = """
query($owner: String!, $name: String!) {
  repository(owner:$owner, name:$name) {
    mergeQueue(branch: "main") {
      entries(first:100) {
        totalCount
        nodes { position baseCommit { oid } headCommit { oid } pullRequest { number headRefOid } }
      }
    }
  }
}
"""


def members(group):
    require(group["base_ref"] == "refs/heads/main", "unexpected queue")
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    result = api(
        "graphql", data={"query": QUEUE, "variables": {"owner": owner, "name": name}}
    )
    require(not result.get("errors"), "queue read failed")
    entries = result["data"]["repository"]["mergeQueue"]["entries"]
    nodes = entries["nodes"]
    require(len(nodes) == entries["totalCount"], "incomplete queue")
    previous = sha(group["base_sha"])
    members = []
    for entry in sorted(nodes, key=lambda e: e["position"]):
        require(entry["baseCommit"]["oid"] == previous, "broken queue chain")
        previous = sha(entry["headCommit"]["oid"])
        pr = entry["pullRequest"]
        members.append((pr["number"], sha(pr["headRefOid"])))
        if previous == sha(group["head_sha"]):
            return members
    raise ValueError("proposed merge group no longer in queue")


def replay(event, reviewers, app_id):
    if "merge_group" in event:
        group = event["merge_group"]
        expected = members(group)
        records = [
            validate(n, group["base_sha"], head, reviewers, app_id)
            for n, head in expected
        ]
        require(members(group) == expected, "queue changed during replay")
        return records
    pr = event["pull_request"]
    return [
        validate(pr["number"], pr["base"]["sha"], pr["head"]["sha"], reviewers, app_id)
    ]


if __name__ == "__main__":
    if len(sys.argv) == 2:
        event = {"pull_request": api(f"pulls/{int(sys.argv[1])}")}
    else:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    reviewers = {int(value) for value in os.environ["REVIEWER_IDS"].split(",")}
    records = replay(event, reviewers, int(os.environ["CODERABBIT_APP_ID"]))
    print(json.dumps(records, indent=2))
