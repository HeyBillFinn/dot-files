#!/usr/bin/env python3

from datetime import date
import importlib.util
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


SCRIPT_PATH = Path(__file__).with_name("git_prune_merged_branches.py")
SPEC = importlib.util.spec_from_file_location("git_prune_merged_branches", SCRIPT_PATH)
assert SPEC and SPEC.loader
git_prune_merged_branches = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(git_prune_merged_branches)


class BranchDateTest(unittest.TestCase):
    def test_extracts_valid_compact_date(self):
        self.assertEqual(
            git_prune_merged_branches.get_branch_date(
                "billfinn/20260715-clean-up-branches"
            ),
            date(2026, 7, 15),
        )

    def test_extracts_valid_dashed_date(self):
        self.assertEqual(
            git_prune_merged_branches.get_branch_date(
                "billfinn/2026-07-15-clean-up-branches"
            ),
            date(2026, 7, 15),
        )

    def test_rejects_undated_or_invalid_branch_dates(self):
        self.assertIsNone(
            git_prune_merged_branches.get_branch_date("billfinn/clean-up-branches")
        )
        self.assertIsNone(
            git_prune_merged_branches.get_branch_date(
                "billfinn/20260230-clean-up-branches"
            )
        )
        self.assertIsNone(
            git_prune_merged_branches.get_branch_date(
                "billfinn/2026-02-30-clean-up-branches"
            )
        )
        self.assertIsNone(
            git_prune_merged_branches.get_branch_date(
                "someone-else/20260715-clean-up-branches"
            )
        )

    def test_subtracts_calendar_months_and_clamps_the_day(self):
        self.assertEqual(
            git_prune_merged_branches.calendar_months_before(date(2026, 5, 31), 3),
            date(2026, 2, 28),
        )

    def test_reads_tip_commit_date_as_last_update(self):
        result = subprocess.CompletedProcess(
            ["git"], returncode=0, stdout="2026-04-02\n", stderr=""
        )

        with patch.object(
            git_prune_merged_branches, "run_command", return_value=result
        ) as run_command:
            last_updated = git_prune_merged_branches.get_ref_last_commit_date(
                "origin/billfinn/branch"
            )

        self.assertEqual(last_updated, date(2026, 4, 2))
        run_command.assert_called_once_with(
            [
                "git",
                "show",
                "-s",
                "--format=%cs",
                "origin/billfinn/branch",
            ]
        )


class CommandTest(unittest.TestCase):
    def test_run_command_raises_instead_of_swallowing_failure(self):
        result = subprocess.CompletedProcess(
            ["git", "bad-command"],
            returncode=2,
            stdout="command stdout\n",
            stderr="command stderr\n",
        )

        with patch.object(
            git_prune_merged_branches.subprocess, "run", return_value=result
        ), patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                git_prune_merged_branches.run_command(["git", "bad-command"])

        self.assertEqual(raised.exception.returncode, 2)
        self.assertEqual(raised.exception.stderr, "command stderr\n")

    def test_expected_non_ancestor_status_is_not_a_command_failure(self):
        result = subprocess.CompletedProcess(
            ["git", "merge-base", "--is-ancestor", "branch", "base"],
            returncode=1,
            stdout="",
            stderr="",
        )

        with patch.object(
            git_prune_merged_branches.subprocess, "run", return_value=result
        ):
            completed = git_prune_merged_branches.run_command(
                result.args, allowed_returncodes=(0, 1)
            )

        self.assertEqual(completed.returncode, 1)

    def test_remote_deletions_are_split_into_bounded_pushes(self):
        branches = {f"tmp-billfinn/branch-{index:02d}" for index in range(23)}
        successful_command = subprocess.CompletedProcess(
            ["git"], returncode=0, stdout="", stderr=""
        )

        with patch.object(
            git_prune_merged_branches,
            "run_command",
            return_value=successful_command,
        ) as run_command, patch("builtins.print"):
            git_prune_merged_branches.delete_remote_branches(branches)

        pushed_batches = [call.args[0][4:] for call in run_command.call_args_list]
        self.assertEqual([len(batch) for batch in pushed_batches], [10, 10, 3])
        self.assertEqual(
            {branch for batch in pushed_batches for branch in batch}, branches
        )


class MainTest(unittest.TestCase):
    def test_deletes_remote_temps_and_only_old_merged_dated_branches(self):
        local_branches = {
            "master",
            "tmp-billfinn/local-temp",
            "billfinn/20260701-old-local",
            "billfinn/20261001-recent-local",
            "billfinn/legacy-stale-local",
            "billfinn/no-date-local",
        }
        remote_branches = {
            "master",
            "tmp-billfinn/remote-temp",
            "billfinn/20260601-old-remote",
            "billfinn/20260101-old-unmerged",
            "billfinn/20260803-exact-cutoff",
            "billfinn/20261001-recent-remote",
            "billfinn/legacy-exact-inactivity",
            "billfinn/legacy-stale-remote",
        }

        def merged(ref, base):
            self.assertEqual(base, "origin/master")
            return not ref.endswith("old-unmerged")

        def last_updated(ref):
            if ref.endswith("legacy-exact-inactivity"):
                return date(2026, 5, 3)
            if "legacy-stale" in ref:
                return date(2026, 4, 1)
            return date(2026, 10, 1)

        successful_command = subprocess.CompletedProcess(
            ["git"], returncode=0, stdout="", stderr=""
        )
        with patch.object(
            git_prune_merged_branches,
            "run_command",
            return_value=successful_command,
        ), patch.object(
            git_prune_merged_branches,
            "get_local_branches",
            return_value=local_branches,
        ), patch.object(
            git_prune_merged_branches,
            "get_remote_branches",
            return_value=remote_branches,
        ), patch.object(
            git_prune_merged_branches,
            "is_branch_merged",
            side_effect=merged,
        ) as is_merged, patch.object(
            git_prune_merged_branches,
            "get_ref_last_commit_date",
            side_effect=last_updated,
        ), patch.object(
            git_prune_merged_branches, "delete_remote_branches"
        ) as delete_remote, patch.object(
            git_prune_merged_branches, "delete_local_branch"
        ) as delete_local, patch("builtins.print"):
            git_prune_merged_branches.main(today=date(2026, 11, 3))

        delete_remote.assert_called_once_with(
            {
                "tmp-billfinn/remote-temp",
                "billfinn/20260601-old-remote",
                "billfinn/legacy-exact-inactivity",
                "billfinn/legacy-stale-remote",
            }
        )
        delete_local.assert_any_call("tmp-billfinn/local-temp")
        delete_local.assert_any_call("billfinn/20260701-old-local")
        delete_local.assert_any_call("billfinn/legacy-stale-local")
        self.assertEqual(delete_local.call_count, 3)
        self.assertEqual(is_merged.call_count, 3)


if __name__ == "__main__":
    unittest.main()
