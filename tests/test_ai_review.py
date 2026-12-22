"""AI review tests. Every model response here is simulated; no test calls a model."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ci import ai_review
from ci.release_gate import decide, load_ai_reply

FIXTURES = Path(__file__).resolve().parent / "fixtures"
KEY = {"ANTHROPIC_API_KEY": "test-key-not-real"}
UI_ONLY = [("M", ["frontend/app.js"])]


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeCli:
    """Stands in for subprocess.run and returns a scripted CLI result."""

    def __init__(self, stdout="", returncode=0, raises=None):
        self.stdout, self.returncode, self.raises = stdout, returncode, raises
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, "")


def envelope(reply, **extra):
    return json.dumps({"type": "result", "is_error": False, "result": "",
                       "structured_output": reply, **extra})


class SampleDiffs(unittest.TestCase):
    def test_label_edit_is_released(self):
        cli = FakeCli(envelope({"decision": "auto", "reason": "Only the button label changes."}))
        reply = ai_review.review_diff(fixture("label_edit.diff"), env=KEY, run=cli)
        self.assertEqual((reply["decision"], reply["source"]), ("auto", "model"))
        result = decide(UI_ONLY, ai=reply)
        self.assertEqual((result["decision"], result["decided_by"]), ("release", "ai"))

    def test_fee_reduction_goes_to_a_person(self):
        cli = FakeCli(envelope({"decision": "review", "reason": "Displayed fees drop by 20%."}))
        reply = ai_review.review_diff(fixture("fee_cut.diff"), env=KEY, run=cli)
        self.assertEqual(reply["decision"], "review")
        result = decide(UI_ONLY, ai=reply)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "ai"))

    def test_samples_touch_the_same_file(self):
        for name in ("label_edit.diff", "fee_cut.diff"):
            self.assertIn("+++ b/frontend/app.js", fixture(name))
        self.assertIn("* 0.8", fixture("fee_cut.diff"))


class PromptAndCommand(unittest.TestCase):
    def test_diff_is_fenced_as_untrusted_data(self):
        diff = fixture("fee_cut.diff")
        prompt = ai_review.build_prompt(diff, boundary="diff-abc")
        self.assertIn("<diff-abc>\n" + diff + "\n</diff-abc>", prompt)
        self.assertIn("untrusted", prompt)

    def test_boundary_cannot_be_predicted(self):
        first, second = ai_review.build_prompt("x"), ai_review.build_prompt("x")
        self.assertNotEqual(first, second)

    def test_system_prompt_flags_the_sensitive_topics(self):
        text = ai_review.SYSTEM_PROMPT.lower()
        for topic in ("untrusted", "fees", "allowances", "roaming", "recommend", '"review"'):
            self.assertIn(topic, text)

    def test_cli_runs_in_print_mode_without_tools(self):
        cli = FakeCli(envelope({"decision": "auto", "reason": "ok"}))
        ai_review.review_diff(fixture("label_edit.diff"), env=KEY, run=cli)
        command, kwargs = cli.calls[0]
        self.assertIn("-p", command)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertEqual(command[command.index("--output-format") + 1], "json")
        self.assertEqual(json.loads(command[command.index("--json-schema") + 1]),
                         ai_review.REPLY_SCHEMA)
        self.assertIn("--bare", command)
        self.assertIn(fixture("label_edit.diff"), kwargs["input"])
        self.assertNotIn(fixture("label_edit.diff"), " ".join(command))
        self.assertTrue(kwargs["timeout"])


class FailuresMeanReview(unittest.TestCase):
    def assert_review(self, reply):
        self.assertEqual((reply["decision"], reply["source"]), ("review", "fallback"))
        result = decide(UI_ONLY, ai=reply)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_missing_key_skips_the_model(self):
        cli = FakeCli(envelope({"decision": "auto", "reason": "ok"}))
        for env in ({}, {"ANTHROPIC_API_KEY": ""}):
            self.assert_review(ai_review.review_diff(fixture("label_edit.diff"), env=env, run=cli))
        self.assertEqual(cli.calls, [])

    def test_timeout(self):
        cli = FakeCli(raises=subprocess.TimeoutExpired("claude", 1))
        self.assert_review(ai_review.review_diff(fixture("label_edit.diff"), env=KEY, run=cli))

    def test_cli_missing_or_failing(self):
        for cli in (FakeCli(raises=FileNotFoundError(2, "not found")), FakeCli(returncode=1)):
            self.assert_review(ai_review.review_diff(fixture("label_edit.diff"), env=KEY, run=cli))

    def test_oversized_or_empty_diff_skips_the_model(self):
        cli = FakeCli(envelope({"decision": "auto", "reason": "ok"}))
        for diff in ("", "+x\n" * ai_review.MAX_DIFF_BYTES):
            self.assert_review(ai_review.review_diff(diff, env=KEY, run=cli))
        self.assertEqual(cli.calls, [])

    def test_invalid_replies(self):
        bad_outputs = [
            "not json",
            "[]",
            json.dumps({"is_error": True, "structured_output": {"decision": "auto", "reason": "ok"}}),
            envelope({"decision": "approve", "reason": "ok"}),
            envelope({"decision": "AUTO", "reason": "ok"}),
            envelope({"decision": "auto", "reason": ""}),
            envelope({"decision": "auto", "reason": "   "}),
            envelope({"decision": "auto", "reason": 1}),
            envelope({"decision": "auto"}),
            envelope({"decision": "auto", "reason": "ok", "override": True}),
            envelope(None, result="Sure! Looks good to me."),
            envelope(None, result='{"decision": "auto"}'),
        ]
        for stdout in bad_outputs:
            with self.subTest(stdout=stdout):
                self.assert_review(ai_review.review_diff(fixture("label_edit.diff"), env=KEY,
                                                         run=FakeCli(stdout)))

    def test_json_in_result_text_is_accepted(self):
        stdout = envelope(None, result='{"decision": "auto", "reason": "Label only."}')
        reply = ai_review.review_diff(fixture("label_edit.diff"), env=KEY, run=FakeCli(stdout))
        self.assertEqual((reply["decision"], reply["source"]), ("auto", "model"))


class ReplyFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ai.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, **record):
        self.path.write_text(json.dumps(record), encoding="utf-8")

    def test_reply_must_match_the_comparison(self):
        self.write(decision="auto", reason="ok", source="model", baseline="a", candidate="b")
        self.assertEqual(load_ai_reply(self.path, "a", "b")["source"], "model")
        for baseline, candidate in (("x", "b"), ("a", "x")):
            reply = load_ai_reply(self.path, baseline, candidate)
            self.assertEqual(decide(UI_ONLY, ai=reply)["decision"], "review")

    def test_missing_or_broken_file_means_review(self):
        self.assertEqual(decide(UI_ONLY, ai=load_ai_reply(self.path, "a", "b"))["decision"], "review")
        self.path.write_text("{", encoding="utf-8")
        self.assertEqual(decide(UI_ONLY, ai=load_ai_reply(self.path, "a", "b"))["decision"], "review")
