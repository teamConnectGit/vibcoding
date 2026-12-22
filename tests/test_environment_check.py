import os
import unittest
from unittest import mock

from ci import environment_check
from ci.environment_check import check_environment

BRANCHES = {"protected_branches": False, "custom_branch_policies": True}


def environment(*rules, branch_policy=BRANCHES):
    return {"name": "review-required", "protection_rules": list(rules),
            "deployment_branch_policy": branch_policy}


def reviewers_rule(*logins, prevent=False):
    return {"type": "required_reviewers", "prevent_self_review": prevent,
            "reviewers": [{"type": "User", "reviewer": {"login": login}} for login in logins]}


class ReviewerRule(unittest.TestCase):
    def test_rule_with_a_reviewer_passes(self):
        problems, reviewers, prevent = check_environment(
            environment(reviewers_rule("partner", prevent=True)))
        self.assertEqual(problems, [])
        self.assertEqual(reviewers, ["User partner"])
        self.assertTrue(prevent)

    def test_team_reviewer_counts(self):
        rule = {"type": "required_reviewers",
                "reviewers": [{"type": "Team", "reviewer": {"slug": "release"}}]}
        self.assertEqual(check_environment(environment(rule))[1], ["Team release"])

    def test_missing_rule_fails(self):
        for data in (environment(), environment({"type": "wait_timer", "wait_timer": 5}),
                     environment(reviewers_rule())):
            self.assertTrue(check_environment(data)[0], data)

    def test_unrestricted_branches_fail(self):
        problems, _, _ = check_environment(environment(reviewers_rule("partner"), branch_policy=None))
        self.assertIn("deployments are not limited to selected branches", problems)

    def test_unexpected_answer_fails(self):
        for data in (None, [], "ok"):
            self.assertTrue(check_environment(data)[0])

    def test_no_token_stops_the_run(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "", "GITHUB_STEP_SUMMARY": ""}):
            self.assertEqual(environment_check.main(["--repo", "owner/repo"]), 1)

    def test_api_error_stops_the_run(self):
        import urllib.error
        error = urllib.error.HTTPError("url", 403, "Forbidden", None, None)
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "t", "GITHUB_STEP_SUMMARY": ""}), \
                mock.patch.object(environment_check, "_api", side_effect=error):
            self.assertEqual(environment_check.main(["--repo", "owner/repo"]), 1)

    def test_verified_rule_lets_the_run_continue(self):
        data = environment(reviewers_rule("partner"))
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "t", "GITHUB_STEP_SUMMARY": ""}), \
                mock.patch.object(environment_check, "_api", return_value=data):
            self.assertEqual(environment_check.main(["--repo", "owner/repo"]), 0)
