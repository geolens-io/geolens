"""Offline review replays. No credentials or live PRs required."""

import json
import os
import unittest
from copy import deepcopy
from unittest.mock import call, patch

import advisory
import evidence
import github_api

BASE, HEAD, OTHER, EARLIER, FIRST, GROUP = (c * 40 for c in "abcdef")
PR = {
    "number": 1,
    "commits": 2,
    "draft": False,
    "state": "open",
    "user": {"id": 5, "type": "User"},
    "base": {"sha": BASE, "ref": "main"},
    "head": {"sha": HEAD, "repo": {"id": 2}},
    "title": "test",
    "body": "",
    "changed_files": 1,
    "additions": 1,
    "deletions": 1,
}
FILE = {
    "filename": "src/a",
    "patch": "@@ -8,2 +8,2 @@\n same\n-old\n+new",
    "additions": 1,
    "deletions": 1,
}
USER = {"id": 7, "type": "User", "login": "reviewer"}
EVENT = {
    "pull_request": PR,
    "repository": {"id": 2},
    "sender": USER,
    "label": {"name": "claude-review"},
}
MOVED = {**PR, "head": {"sha": OTHER}}
COMMENT = {
    "id": 4,
    "body": advisory.marker(HEAD),
    "user": {"login": "github-actions[bot]"},
}
FINDING = {"path": "src/a", "line": 9, "severity": "P2", "body": "test @user"}
RESULT = json.dumps({"findings": [FINDING]})


@patch.dict(
    os.environ, GH_TOKEN="synthetic-gh-value", OAUTH_TOKEN="synthetic-review-value"
)
class Advisory(unittest.TestCase):
    def test_models(self):
        for path in ("records/router.py", "write_recheck.py", "authorization.py"):
            sensitive = "backend/app/modules/catalog/" + path
            for key in ("filename", "previous_filename"):
                self.assertEqual(
                    advisory.model([{**FILE, key: sensitive}], ""), "claude-opus-5-5"
                )
        self.assertEqual(
            advisory.model([{**FILE, "additions": 799}], ""), "claude-sonnet-5-5"
        )
        self.assertEqual(
            advisory.model([{**FILE, "additions": 800}], ""), "claude-opus-5-5"
        )
        self.assertEqual(advisory.model([FILE], "custom-1"), "custom-1")
        with self.assertRaises(ValueError):
            advisory.model([FILE], "bad\nmodel")

    @patch("advisory.api")
    def test_draft_and_fork_require_authorized_label(self, api):
        for change in ({"draft": True}, {"head": {"sha": HEAD, "repo": {"id": 9}}}):
            event = {**EVENT, "pull_request": {**PR, **change}}
            with self.assertRaises(advisory.Skip):
                advisory.request(event, False)
            api.side_effect = [{"permission": "read"}]
            with self.assertRaises(advisory.Skip):
                advisory.request(event, True)
            api.side_effect = [{"permission": "write"}, []]
            self.assertTrue(advisory.request(event, True))

    @patch("advisory.api")
    def test_one_attempt_per_head_even_on_exhaustion(self, api):
        api.return_value = []
        self.assertTrue(advisory.request(EVENT, False))
        with self.assertRaises(advisory.Skip):
            advisory.publish(PR, "", [FILE], COMMENT)
        reason = {
            "id": 5,
            "user": USER,
            "html_url": "https://example.invalid/#issuecomment-5",
            "body": f"/claude-review {HEAD} retry with narrower focus",
        }
        for history in (
            [COMMENT],
            [COMMENT, {**reason, "id": 3}],
            [COMMENT, {**reason, "user": {**USER, "id": 8}}],
        ):
            api.side_effect = [{"permission": "write"}, history]
            with self.assertRaises(advisory.Skip):
                advisory.request(EVENT, True)
        api.side_effect = [{"permission": "write"}, [COMMENT, reason]]
        self.assertIn("5", advisory.request(EVENT, True))
        api.side_effect = [[COMMENT]]
        self.assertTrue(
            advisory.request(
                {**EVENT, "pull_request": {**PR, "head": {**PR["head"], "sha": OTHER}}},
                False,
            )
        )

    @patch.dict(
        os.environ,
        GITHUB_SERVER_URL="https://example.invalid",
        GITHUB_REPOSITORY="org/repo",
        GITHUB_RUN_ID="8",
        GITHUB_OUTPUT="output",
        MODEL_OVERRIDE="",
    )
    @patch("advisory.Path")
    @patch("advisory.api")
    def test_push_then_label_starts_one_review_and_patches_only_its_comment(
        self, api, path
    ):
        api.side_effect = [[], {"files": [FILE]}, PR, PR, COMMENT]
        advisory.prepare(EVENT, False)
        context = json.loads(path.return_value.write_text.call_args.args[0])
        self.assertEqual((context["base"], context["head"]), (BASE, HEAD))
        reservation = {**COMMENT, **api.call_args.kwargs["data"]}
        self.assertIn(HEAD, reservation["body"])
        self.assertIn(
            "comment=4",
            path.return_value.open.return_value.__enter__.return_value.write.call_args_list[
                0
            ].args[0],
        )
        api.side_effect = [PR, {}, {"permission": "write"}, [reservation]]
        advisory.publish(PR, '{"findings":[]}', context["files"], reservation)
        self.assertIn(f"Clean at {HEAD}", api.call_args.kwargs["data"]["body"])
        with self.assertRaises(advisory.Skip):
            advisory.prepare(EVENT, True)
        self.assertEqual(
            sum(c.args[0] == "issues/1/comments" for c in api.call_args_list), 1
        )

    @patch.dict(
        os.environ,
        GITHUB_SERVER_URL="https://example.invalid",
        GITHUB_REPOSITORY="org/repo",
        GITHUB_RUN_ID="8",
        GITHUB_OUTPUT="output",
    )
    @patch("advisory.Path")
    @patch("advisory.api")
    def test_pinned_context_rejects_moved_and_partial_diffs(self, api, path):
        for live in (
            MOVED,
            {**PR, "base": {"ref": "main", "sha": OTHER}},
            {**PR, "changed_files": 301},
        ):
            api.side_effect = [[], {"files": [FILE]}, live, live, COMMENT]
            with self.assertRaises(advisory.Skip):
                advisory.prepare(EVENT, False)
            self.assertEqual(
                api.call_args_list[-2], call(f"compare/{BASE}...{HEAD}?per_page=1")
            )
        with self.assertRaises(advisory.Skip):
            advisory.changed_lines({**FILE, "patch": ""})

    @patch("advisory.api")
    def test_stale_results_never_rewrite_a_summary(self, api):
        for result in (RESULT, '{"findings":[]}'):
            api.side_effect = [MOVED]
            with self.assertRaises(advisory.Skip):
                advisory.publish(PR, result, [FILE], COMMENT)
        api.side_effect = [PR, {}, MOVED]
        with self.assertRaises(advisory.Skip):
            advisory.publish(PR, RESULT, [FILE], COMMENT)
        self.assertEqual(api.call_args_list[-2].kwargs["data"]["commit_id"], HEAD)
        self.assertFalse(
            any(c.kwargs.get("method") == "PATCH" for c in api.call_args_list)
        )

    @patch("advisory.api")
    def test_validation_and_commit_scoped_publication(self, api):
        for finding in (
            {**FINDING, "line": 8},
            {**FINDING, "body": os.environ["GH_TOKEN"]},
        ):
            with self.assertRaises(ValueError):
                advisory.publish(
                    PR, json.dumps({"findings": [finding]}), [FILE], COMMENT
                )
        api.assert_not_called()
        api.side_effect = [PR, {}, PR, {}]
        advisory.publish(PR, RESULT, [FILE], COMMENT)
        review = api.call_args_list[1].kwargs["data"]
        self.assertEqual(review["event"], "COMMENT")
        self.assertNotIn("@user", review["comments"][0]["body"])
        self.assertEqual(api.call_args.args[0], "issues/comments/4")
        self.assertEqual(api.call_args.kwargs["method"], "PATCH")
        self.assertIn("P2=1", api.call_args.kwargs["data"]["body"])

    @patch("advisory.api")
    @patch("advisory.sys.argv", ["advisory.py", "prepare"])
    @patch.dict(os.environ, REVIEW_ENABLED="false", GITHUB_EVENT_PATH="event")
    @patch("advisory.Path.read_text", return_value=json.dumps(EVENT))
    def test_disabled(self, _, api):
        with self.assertRaisesRegex(advisory.Skip, "disabled"):
            advisory.main()
        api.assert_not_called()


def approval(head=HEAD, covered=HEAD):
    return {
        "user": USER,
        "id": 9,
        "commit_id": head,
        "state": "APPROVED",
        "body": f"GeoLens review v1 base={BASE} head={head} coderabbit={covered}",
    }


def checks(head=HEAD, **changes):
    return {
        "total_count": 1,
        "check_runs": [
            {
                "app": {"id": 8},
                "name": "CodeRabbit",
                "head_sha": head,
                "status": "completed",
                "id": 3,
                "conclusion": "success",
                **changes,
            }
        ],
    }


COMPARE = {"merge_base_commit": {"sha": BASE}}
COMMITS = [{"author": None, "committer": None, "sha": sha} for sha in (EARLIER, HEAD)]


@patch.dict(os.environ, GITHUB_REPOSITORY="org/repo")
class Evidence(unittest.TestCase):
    @patch("evidence.api")
    def test_replay_requires_current_independent_approval_and_trusted_check(self, api):
        api.side_effect = [PR, COMPARE, [approval()], COMMITS, checks(), PR]
        self.assertEqual(evidence.replay(EVENT, {7}, 8)[0]["reviewer_id"], 7)
        for review in (
            approval(EARLIER),
            {**approval(), "commit_id": EARLIER},
            {**approval(), "user": {**USER, "id": 5}},
            {**approval(), "state": "DISMISSED"},
            {**approval(), "body": "looks good"},
            {**approval(), "body": approval()["body"].replace(BASE, OTHER)},
        ):
            api.side_effect = [PR, COMPARE, [review], COMMITS, checks(), PR]
            with self.assertRaises(ValueError):
                evidence.replay(EVENT, {5, 7}, 8)
        api.side_effect = [
            PR,
            COMPARE,
            [approval()],
            [{**COMMITS[0], "author": USER}, COMMITS[1]],
        ]
        with self.assertRaisesRegex(ValueError, "contributed"):
            evidence.replay(EVENT, {7}, 8)
        for check in (
            checks(app={"id": 9}),
            checks(conclusion="neutral"),
            checks(EARLIER),
        ):
            api.side_effect = [PR, COMPARE, [approval()], COMMITS, check]
            with self.assertRaises(ValueError):
                evidence.replay(EVENT, {7}, 8)
        api.side_effect = [PR, COMPARE, [approval()], COMMITS, checks(), MOVED]
        with self.assertRaises(ValueError):
            evidence.replay(EVENT, {7}, 8)

    @patch("evidence.api")
    def test_prior_success_requires_covered_ancestor_on_this_pr(self, api):
        start = [PR, COMPARE, [approval(HEAD, EARLIER)]]
        api.side_effect = start + [
            COMMITS,
            {"status": "ahead"},
            checks(EARLIER),
            PR,
        ]
        self.assertEqual(evidence.replay(EVENT, {7}, 8)[0]["coderabbit"], EARLIER)
        api.side_effect = start + [[{**COMMITS[0], "sha": OTHER}, COMMITS[1]]]
        with self.assertRaises(ValueError):
            evidence.replay(EVENT, {7}, 8)

    @patch("evidence.api")
    def test_intentional_skip_only_for_dependency_bot(self, api):
        bot = {**PR, "user": {"login": "dependabot[bot]", "type": "Bot", "id": 10}}
        for pr in (bot, {**bot, "user": {**USER, "id": 10}}):
            api.side_effect = [
                pr,
                COMPARE,
                [approval(HEAD, "dependabot-skip")],
                COMMITS,
                checks(
                    conclusion="skipped",
                    output={"title": "author ignored by configuration"},
                ),
                pr,
            ]
            if pr == bot:
                self.assertEqual(
                    evidence.replay(EVENT, {7}, 8)[0]["coderabbit"],
                    "dependabot-skip",
                )
            else:
                with self.assertRaises(ValueError):
                    evidence.replay(EVENT, {7}, 8)

    @patch("evidence.api")
    def test_group_replays_all_members_and_rejects_changed_queue(self, api):
        event = {
            "merge_group": {
                "base_ref": "refs/heads/main",
                "base_sha": BASE,
                "head_sha": GROUP,
            }
        }
        nodes = [
            {
                "position": i,
                "baseCommit": {"oid": base},
                "headCommit": {"oid": head},
                "pullRequest": {"number": i, "headRefOid": pr},
            }
            for i, base, head, pr in ((1, BASE, FIRST, HEAD), (2, FIRST, GROUP, OTHER))
        ]
        queue = {
            "data": {
                "repository": {
                    "mergeQueue": {"entries": {"totalCount": 2, "nodes": nodes}}
                }
            }
        }
        second = {**MOVED, "number": 2}
        reads = [
            queue,
            PR,
            COMPARE,
            [approval()],
            COMMITS,
            checks(),
            PR,
            second,
            COMPARE,
            [approval(OTHER, OTHER)],
            [COMMITS[0], {**COMMITS[1], "sha": OTHER}],
            checks(OTHER),
            second,
        ]
        api.side_effect = reads + [queue]
        self.assertEqual([r["pr"] for r in evidence.replay(event, {7}, 8)], [1, 2])
        stale = deepcopy(queue)
        stale["data"]["repository"]["mergeQueue"]["entries"]["nodes"][0]["pullRequest"][
            "headRefOid"
        ] = EARLIER
        api.side_effect = reads + [stale]
        with self.assertRaises(ValueError):
            evidence.replay(event, {7}, 8)
        api.side_effect = reads[:9] + [[approval()]]
        with self.assertRaises(ValueError):
            evidence.replay(event, {7}, 8)

    @patch("github_api.subprocess.check_output", return_value=b"[[1],[2]]")
    def test_pagination(self, run):
        self.assertEqual(github_api.api("pulls/1/reviews", pages=True), [1, 2])
        self.assertIn("--paginate", run.call_args.args[0])
