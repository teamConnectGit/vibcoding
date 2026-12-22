import os
import unittest
import urllib.error
from unittest import mock

from ci import publish_guard
from ci.publish_guard import check

SHA = "a" * 40
NEWER = "b" * 40


class PublishGuard(unittest.TestCase):
    def test_latest_commit_with_matching_environment_publishes(self):
        self.assertEqual(check(SHA, "release", "github-pages", SHA), [])
        self.assertEqual(check(SHA, "review", "review-required", SHA), [])

    def test_newer_commit_on_main_stops_the_release(self):
        problems = check(SHA, "release", "github-pages", NEWER)
        self.assertTrue(any("main has moved on" in problem for problem in problems))

    def test_unconfirmed_head_stops_the_release(self):
        self.assertTrue(check(SHA, "review", "review-required", None))

    def test_only_fixed_decisions_and_environments(self):
        for decision, environment in (("skip", "github-pages"), ("auto", "github-pages"),
                                      ("release", "review-required"),
                                      ("review", "github-pages"),
                                      ("Ship it! github-pages", "github-pages")):
            self.assertTrue(check(SHA, decision, environment, SHA), (decision, environment))

    def run_main(self, head=None, error=None):
        env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "owner/repo"}
        patch = (mock.patch.object(publish_guard, "_api", side_effect=error) if error else
                 mock.patch.object(publish_guard, "_api", return_value={"sha": head}))
        with mock.patch.dict(os.environ, env), patch:
            return publish_guard.main(["--candidate", SHA, "--decision", "review",
                                       "--environment", "review-required"])

    def test_main_reads_the_head_of_main(self):
        self.assertEqual(self.run_main(head=SHA), 0)
        self.assertEqual(self.run_main(head=NEWER), 1)
        self.assertEqual(self.run_main(head="short"), 1)
        self.assertEqual(self.run_main(error=urllib.error.URLError("down")), 1)
