import subprocess
import tempfile
import unittest
from pathlib import Path

from ci.ai_review import eligible_diff
from ci.release_gate import decide, evaluate, find_baseline, parse_name_status, summary

UI = "frontend/app.js"
AUTO = {"decision": "auto", "reason": "label wording only", "source": "model"}


def changes(*paths):
    return [("M", [path]) for path in paths]


class DecisionRules(unittest.TestCase):
    def test_ui_only_patch_can_be_released_by_ai(self):
        result = decide(changes("frontend/index.html", "frontend/style.css", UI), ai=AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("release", "ai"))

    def test_ui_only_patch_without_ai_goes_to_a_person(self):
        result = decide(changes(UI))
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))
        self.assertTrue(result["ai_eligible"])

    def test_ai_asking_for_review_is_respected(self):
        result = decide(changes(UI), ai={**AUTO, "decision": "review"})
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "ai"))

    def test_invalid_ai_reply_needs_a_person(self):
        for bad in ({**AUTO, "decision": "AUTO"}, {**AUTO, "decision": "approve"},
                    {**AUTO, "reason": ""}, {**AUTO, "reason": "   "}, {**AUTO, "reason": 5},
                    {"decision": "auto", "source": "model"}, "auto"):
            result = decide(changes(UI), ai=bad)
            self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"), bad)

    def test_fallback_auto_is_not_a_model_answer(self):
        result = decide(changes(UI), ai={**AUTO, "source": "fallback"})
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_mixed_ui_and_sql_patch_ignores_ai_auto(self):
        result = decide(changes(UI, "db/002_discounts.sql"), ai=AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))
        self.assertFalse(result["ai_eligible"])
        self.assertIn("db/002_discounts.sql", result["reason"])

    def test_every_non_ui_path_needs_a_person(self):
        for path in ("api/plans.py", "db/001_plans.sql", "tests/test_catalog.py",
                     ".github/workflows/release.yml", "ci/release_gate.py", "app.py",
                     "frontend/sevan.svg", "frontend/new.js", "Frontend/app.js"):
            result = decide(changes(path), ai=AUTO)
            self.assertEqual(result["decision"], "review", path)
            self.assertEqual(result["decided_by"], "code", path)

    def test_both_sides_of_a_rename_count(self):
        for pair in ([UI, "frontend/main.js"], ["db/001_plans.sql", UI]):
            result = decide([("R100", pair)], ai=AUTO)
            self.assertEqual(result["decision"], "review", pair)

    def test_deleting_a_migration_needs_a_person(self):
        result = decide([("D", ["db/001_plans.sql"])], ai=AUTO)
        self.assertEqual(result["decision"], "review")

    def test_no_baseline_needs_a_person(self):
        result = decide(changes(UI), baseline_problem="no publish found", ai=AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_nothing_changed_is_skipped(self):
        self.assertEqual(decide([], ai=AUTO)["decision"], "skip")


class NameStatusParsing(unittest.TestCase):
    def test_renames_copies_and_deletions(self):
        raw = "M\0frontend/app.js\0R087\0db/a.sql\0frontend/style.css\0C100\0x\0y\0D\0tests/t.py\0"
        self.assertEqual(parse_name_status(raw), [
            ("M", ["frontend/app.js"]),
            ("R087", ["db/a.sql", "frontend/style.css"]),
            ("C100", ["x", "y"]),
            ("D", ["tests/t.py"]),
        ])

    def test_truncated_output_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_name_status("R100\0only-one-path\0")


class BaselineFromHistory(unittest.TestCase):
    def run_(self, run_id, sha, **overrides):
        return {"id": run_id, "head_sha": sha, "event": "push",
                "head_branch": "main", "conclusion": "success", **overrides}

    def test_newest_run_whose_publish_job_ran(self):
        runs = [
            self.run_(5, "e", event="pull_request"),
            self.run_(4, "d", head_branch="feature"),
            self.run_(3, "c"),                      # test-only: publish skipped
            self.run_(2, "b", conclusion="failure"),
            self.run_(1, "a"),                      # really published
        ]
        jobs = {
            3: [{"name": "Test and build", "conclusion": "success"},
                {"name": "Publish to GitHub Pages", "conclusion": "skipped"}],
            1: [{"name": "Test and build", "conclusion": "success"},
                {"name": "Publish to GitHub Pages", "conclusion": "success"}],
        }
        self.assertEqual(find_baseline(runs, lambda run_id: jobs.get(run_id, [])), "a")

    def test_no_publish_ever_means_no_baseline(self):
        runs = [self.run_(1, "a")]
        self.assertIsNone(find_baseline(runs, lambda _: [{"name": "Test and build",
                                                          "conclusion": "success"}]))


class GitHistory(unittest.TestCase):
    """End to end against a throwaway repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write(UI, "console.log(1);\n")
        self.write("frontend/style.css", "body{}\n")
        self.write("db/001_plans.sql", "CREATE TABLE plans (id TEXT);\n")
        self.published = self.commit("starter")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def decision(self, candidate, ai=AUTO):
        return evaluate(candidate, self.published, ai, cwd=self.repo)

    def test_ui_only_patch(self):
        self.write(UI, "console.log(2);\n")
        found, result = self.decision(self.commit("ui"))
        self.assertEqual(found, [("M", [UI])])
        self.assertEqual((result["decision"], result["decided_by"]), ("release", "ai"))

    def test_mixed_patch_cannot_be_released_by_ai(self):
        self.write("frontend/style.css", "body{color:red}\n")
        self.write("db/002_discounts.sql", "ALTER TABLE plans ADD discount INTEGER;\n")
        _, result = self.decision(self.commit("mixed"))
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_rejected_migration_stays_until_reverted_or_published(self):
        self.write("db/002_discounts.sql", "ALTER TABLE plans ADD discount INTEGER;\n")
        rejected = self.commit("migration, not published")
        self.write(UI, "console.log(2);\n")
        later = self.commit("ui on top")
        found, result = self.decision(later)
        self.assertIn(("A", ["db/002_discounts.sql"]), found)
        self.assertEqual(result["decision"], "review")

        self.git("rm", "-q", "db/002_discounts.sql")
        _, result = self.decision(self.commit("revert migration"))
        self.assertEqual(result["decision"], "release")

        self.published = rejected  # once it is published, it drops out of the diff
        _, result = self.decision(later)
        self.assertEqual(result["decision"], "release")

    def test_only_ui_only_diffs_are_sent_to_the_model(self):
        self.write(UI, "console.log(2);\n")
        ui_only = self.commit("ui")
        diff = eligible_diff(self.published, ui_only, cwd=self.repo)
        self.assertIn("+console.log(2);", diff)
        self.write("db/002_discounts.sql", "ALTER TABLE plans ADD discount INTEGER;\n")
        self.assertIsNone(eligible_diff(self.published, self.commit("mixed"), cwd=self.repo))

    def test_rename_out_of_the_ui_files(self):
        self.git("mv", UI, "frontend/main.js")
        found, result = self.decision(self.commit("rename"))
        self.assertEqual(found[0][1], [UI, "frontend/main.js"])
        self.assertEqual(result["decision"], "review")

    def test_baseline_outside_history_is_not_trusted(self):
        self.git("checkout", "-q", "-b", "side")
        self.write(UI, "side\n")
        side = self.commit("side")
        self.git("checkout", "-q", "main")
        self.write(UI, "main\n")
        head = self.commit("main")
        _, result = evaluate(head, side, AUTO, cwd=self.repo)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))
        _, result = evaluate(head, "0" * 40, AUTO, cwd=self.repo)
        self.assertEqual(result["decision"], "review")

    def test_summary_names_both_commits_paths_and_decider(self):
        self.write(UI, "console.log(2);\n")
        head = self.commit("ui")
        found, result = self.decision(head)
        text = summary(head, self.published, found, result)
        for expected in (head, self.published, UI, "release", "Decided by | ai"):
            self.assertIn(expected, text)
