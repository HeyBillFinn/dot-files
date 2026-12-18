#!/usr/bin/python3

import importlib.util
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("pay_ci_passed.py")
SPEC = importlib.util.spec_from_file_location("pay_ci_passed", MODULE_PATH)
pay_ci_passed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pay_ci_passed)


class MergeQueueSubmissionTest(unittest.TestCase):
    submission_id = "10958850-43fe-4165-b4e8-c105c148f6c7"

    def setUp(self):
        pay_ci_passed.mergeq_submission_build_tokens_cache.clear()
        pay_ci_passed.commit_branch_names_cache.clear()

    def test_accepts_submission_id_or_url(self):
        self.assertEqual(
            pay_ci_passed.get_mergeq_submission_id(self.submission_id),
            self.submission_id,
        )
        self.assertEqual(
            pay_ci_passed.get_mergeq_submission_id(
                f"https://cibot.corp.stripe.com/mergeq/submissions/{self.submission_id}?tab=events"
            ),
            self.submission_id,
        )
        self.assertIsNone(pay_ci_passed.get_mergeq_submission_id("not-a-submission"))

    def test_parses_pull_request_url(self):
        pr_url = "https://git.corp.stripe.com/stripe-internal/android/pull/24721"
        self.assertEqual(
            pay_ci_passed.parse_pull_request_url(pr_url),
            {
                "url": pr_url,
                "origin": "git.corp.stripe.com",
                "owner": "stripe-internal",
                "repo": "android",
                "number": 24721,
            },
        )
        self.assertIsNone(pay_ci_passed.parse_pull_request_url("not-a-pr"))

    def test_resolves_pull_request_to_submission_or_head(self):
        pr_url = "https://git.corp.stripe.com/stripe-internal/android/pull/24721"
        pr_ref = pay_ci_passed.parse_pull_request_url(pr_url)

        with patch.object(
            pay_ci_passed,
            "get_active_mergeq_submission_for_pr",
            return_value=self.submission_id,
        ) as get_submission:
            self.assertEqual(pay_ci_passed.resolve_watch_ref(pr_url), self.submission_id)
        get_submission.assert_called_once_with(pr_ref)

        with patch.object(
            pay_ci_passed,
            "get_active_mergeq_submission_for_pr",
            return_value=None,
        ), patch.object(
            pay_ci_passed,
            "get_pull_request_head_sha",
            return_value="pr-head-sha",
        ) as get_head:
            self.assertEqual(pay_ci_passed.resolve_watch_ref(pr_url), "pr-head-sha")
        get_head.assert_called_once_with(pr_ref)

        with patch.object(
            pay_ci_passed,
            "get_active_mergeq_submission_for_pr",
            return_value=None,
        ), patch.object(
            pay_ci_passed,
            "get_pull_request_head_sha",
            return_value="pr-head-sha",
        ):
            self.assertEqual(
                pay_ci_passed.resolve_watch_target(pr_url),
                ("pr-head-sha", "stripe-internal/android"),
            )

    def test_reads_direct_submission_response(self):
        response = SimpleNamespace(
            stdout=json.dumps(
                {
                    "id": self.submission_id,
                    "status": "TESTING_CHANGE",
                    "builds": [{"build_token": "bui_one"}],
                }
            ).encode()
        )
        with patch.object(pay_ci_passed.subprocess, "run", return_value=response) as run:
            submission = pay_ci_passed.get_mergeq_submission(self.submission_id)

        self.assertEqual(submission["status"], "TESTING_CHANGE")
        command = run.call_args.args[0]
        self.assertIn(
            f"api/mergeq/submissions/{self.submission_id}",
            command[-1],
        )

    def test_finds_active_submission_for_current_pr(self):
        submissions = [
            {"id": "old-submission", "status": "MERGED"},
            {"id": self.submission_id, "status": "TESTING_CHANGE"},
        ]
        with patch.object(pay_ci_passed, "get_current_pr_number", return_value=24746), patch.object(
            pay_ci_passed,
            "get_git_repo",
            return_value="stripe-internal/android",
        ), patch.object(
            pay_ci_passed,
            "get_git_origin",
            return_value="git.corp.stripe.com",
        ), patch.object(
            pay_ci_passed,
            "get_mergeq_pr_submissions",
            return_value=submissions,
        ) as get_submissions:
            active_id = pay_ci_passed.get_active_mergeq_submission_for_current_pr()

        self.assertEqual(active_id, self.submission_id)
        get_submissions.assert_called_once_with(
            "git.corp.stripe.com", "stripe-internal", "android", 24746
        )

    def test_reads_pr_submission_list_response(self):
        response = SimpleNamespace(
            stdout=json.dumps({"submissions": [{"id": self.submission_id}]}).encode()
        )
        with patch.object(pay_ci_passed.subprocess, "run", return_value=response) as run:
            submissions = pay_ci_passed.get_mergeq_pr_submissions(
                "git.corp.stripe.com", "stripe-internal", "android", 24746
            )

        self.assertEqual(submissions[0]["id"], self.submission_id)
        self.assertIn(
            "api/mergeq/submissions/git.corp.stripe.com/stripe-internal/android/pull/24746",
            run.call_args.args[0][-1],
        )

    def test_no_arg_default_prefers_submission_then_falls_back_to_head(self):
        with patch.object(
            pay_ci_passed,
            "get_active_mergeq_submission_for_current_pr",
            return_value=self.submission_id,
        ):
            self.assertEqual(pay_ci_passed.get_default_ref(), self.submission_id)

        with patch.object(
            pay_ci_passed,
            "get_active_mergeq_submission_for_current_pr",
            return_value=None,
        ), patch.object(
            pay_ci_passed.subprocess,
            "run",
            return_value=SimpleNamespace(stdout=b"head-sha\n"),
        ) as run:
            self.assertEqual(pay_ci_passed.get_default_ref(), "head-sha")
        run.assert_called_once_with(
            ["git", "rev-parse", "HEAD"],
            stdout=pay_ci_passed.subprocess.PIPE,
            stderr=pay_ci_passed.subprocess.STDOUT,
        )

    def test_extracts_and_deduplicates_build_tokens(self):
        submission = {
            "builds": [
                {"build_token": "bui_one"},
                {"build_token": "bui_one"},
                {"token": "bui_two"},
                {},
            ]
        }
        self.assertEqual(
            pay_ci_passed.get_mergeq_submission_build_tokens(submission),
            ["bui_one", "bui_two"],
        )

    def test_accumulates_builds_across_submission_polls(self):
        submissions = [
            {"status": "TESTING_CHANGE", "builds": [{"build_token": "bui_one"}]},
            {"status": "TESTING_CHANGE", "builds": [{"build_token": "bui_two"}]},
        ]
        with patch.object(
            pay_ci_passed,
            "get_mergeq_submission",
            side_effect=submissions,
        ), patch.object(
            pay_ci_passed,
            "handle_build",
            side_effect=lambda token: [{"Job": token}],
        ):
            first_jobs = pay_ci_passed.handle_mergeq_submission(self.submission_id)
            second_jobs = pay_ci_passed.handle_mergeq_submission(self.submission_id)

        self.assertEqual([job["Job"] for job in first_jobs], ["bui_one"])
        self.assertEqual(
            [job["Job"] for job in second_jobs],
            ["bui_one", "bui_two"],
        )

    def test_mergeq_build_group_uses_build_group_watcher(self):
        with patch.object(
            pay_ci_passed,
            "get_mergeq_submission",
            return_value={
                "status": "IN_TREE_OB",
                "builds": [{"build_token": "bg_VF5e7CEbNwGmL1"}],
            },
        ), patch.object(
            pay_ci_passed,
            "handle_build_group",
            return_value=[{"Job": "integration"}],
        ) as handle_group, patch.object(
            pay_ci_passed,
            "handle_build",
        ) as handle_build:
            jobs = pay_ci_passed.handle_mergeq_submission(self.submission_id)

        self.assertEqual(jobs, [{"Job": "integration"}])
        handle_group.assert_called_once_with("bg_VF5e7CEbNwGmL1")
        handle_build.assert_not_called()

    def test_waits_without_builds_and_reports_terminal_statuses(self):
        with patch.object(
            pay_ci_passed,
            "get_mergeq_submission",
            return_value={"status": "QUEUED", "builds": []},
        ):
            with self.assertRaises(pay_ci_passed.BuildNotAvailableYet):
                pay_ci_passed.handle_mergeq_submission(self.submission_id)

        with patch.object(
            pay_ci_passed,
            "get_mergeq_submission",
            return_value={"status": "FAILED", "builds": []},
        ):
            with self.assertRaises(pay_ci_passed.MergeQueueSubmissionFailed):
                pay_ci_passed.handle_mergeq_submission(self.submission_id)

        with patch.object(
            pay_ci_passed,
            "get_mergeq_submission",
            return_value={"status": "MERGED", "builds": []},
        ):
            with self.assertRaises(pay_ci_passed.MergeQueueSubmissionPassed):
                pay_ci_passed.handle_mergeq_submission(self.submission_id)

    def test_retries_when_build_token_exists_before_build_record(self):
        response = SimpleNamespace(stdout=b'{"error":"build not found"}')
        with patch.object(pay_ci_passed.subprocess, "run", return_value=response):
            with self.assertRaises(pay_ci_passed.BuildNotAvailableYet):
                pay_ci_passed.handle_build("bui_not_materialized_yet")

    def test_resolves_exact_open_pr_head_without_fetching(self):
        with patch.object(
            pay_ci_passed,
            "get_open_pr_branches",
            return_value=[
                {
                    "name": "billfinn/ownership-migration-incremental-commits",
                    "head_sha": "target-sha",
                }
            ],
        ), patch.object(
            pay_ci_passed,
            "get_current_branch_name",
            return_value="master",
        ), patch.object(
            pay_ci_passed,
            "branch_contains_commit",
        ) as contains:
            branches = pay_ci_passed.get_branch_names_for_commit(
                "TARGET-SHA", "stripe-internal/mint"
            )

        self.assertEqual(
            branches,
            ["billfinn/ownership-migration-incremental-commits"],
        )
        contains.assert_not_called()

    def test_resolves_commit_in_open_pr_history(self):
        with patch.object(
            pay_ci_passed,
            "get_open_pr_branches",
            return_value=[{"name": "billfinn/feature", "head_sha": "tip-sha"}],
        ), patch.object(
            pay_ci_passed,
            "get_current_branch_name",
            return_value="master",
        ), patch.object(
            pay_ci_passed,
            "branch_contains_commit",
            side_effect=lambda commit, branch: branch == "billfinn/feature",
        ):
            branches = pay_ci_passed.get_branch_names_for_commit(
                "ancestor-sha", "stripe-internal/mint"
            )

        self.assertEqual(branches, ["billfinn/feature"])

    def test_queries_cibot_with_inferred_branch(self):
        response = SimpleNamespace(
            stdout=b'{"build_groups":[{"token":"bg_one"}]}'
        )
        with patch.object(
            pay_ci_passed,
            "get_branch_names_for_commit",
            return_value=["billfinn/feature/with-slash"],
        ), patch.object(
            pay_ci_passed.subprocess,
            "run",
            return_value=response,
        ) as run:
            groups = pay_ci_passed.get_build_group_tokens(
                "target-sha", "stripe-internal/mint"
            )

        self.assertEqual(groups, ["bg_one"])
        command = run.call_args.args[0]
        self.assertIn(
            "commit/target-sha/build_groups?branch=billfinn%2Ffeature%2Fwith-slash",
            command[-1],
        )

    def test_waits_when_build_group_lookup_is_pending(self):
        response = SimpleNamespace(stdout=b'{"build_groups":[],"status":"PENDING"}')
        with patch.object(
            pay_ci_passed,
            "get_branch_names_for_commit",
            return_value=["billfinn/feature"],
        ), patch.object(
            pay_ci_passed.subprocess,
            "run",
            return_value=response,
        ):
            with self.assertRaises(pay_ci_passed.BuildNotAvailableYet):
                pay_ci_passed.get_build_group_tokens(
                    "target-sha", "stripe-internal/mint"
                )


if __name__ == "__main__":
    unittest.main()
