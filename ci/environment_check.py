"""Stop the release run unless GitHub confirms the review-required environment rule.

The environment must exist, have a Required reviewers rule naming at least one
reviewer, and be limited to selected branches. If GitHub cannot be asked, or the
answer is unexpected, the rule counts as unverified and the run stops.

CI: python3 -m ci.environment_check --environment review-required
"""
import argparse
import os
import sys
import urllib.error

from ci.release_gate import _api

ENVIRONMENT = "review-required"


def _reviewer_name(entry):
    reviewer = entry.get("reviewer") or {}
    name = reviewer.get("login") or reviewer.get("slug") or reviewer.get("name")
    return f"{entry.get('type', '?')} {name}" if name else None


def check_environment(data):
    """Return (problems, reviewers, prevent_self_review) for an environment object."""
    if not isinstance(data, dict):
        return ["GitHub returned an unexpected answer"], [], False
    rules = [rule for rule in data.get("protection_rules") or []
             if isinstance(rule, dict) and rule.get("type") == "required_reviewers"]
    problems, reviewers = [], []
    if not rules:
        problems.append("no Required reviewers rule")
    else:
        reviewers = [name for name in map(_reviewer_name, rules[0].get("reviewers") or []) if name]
        if not reviewers:
            problems.append("the Required reviewers rule names no reviewer")
    if not data.get("deployment_branch_policy"):
        problems.append("deployments are not limited to selected branches")
    prevent_self_review = bool(rules and rules[0].get("prevent_self_review"))
    return problems, reviewers, prevent_self_review


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--environment", default=ENVIRONMENT)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    if not token or not args.repo:
        problems, reviewers, prevent = ["no GITHUB_TOKEN or repository to ask"], [], False
    else:
        try:
            data = _api(f"{api_url}/repos/{args.repo}/environments/{args.environment}", token)
            problems, reviewers, prevent = check_environment(data)
        except urllib.error.HTTPError as error:
            reason = "environment not found" if error.code == 404 else f"GitHub answered HTTP {error.code}"
            problems, reviewers, prevent = [reason], [], False
        except (urllib.error.URLError, OSError, ValueError) as error:
            problems, reviewers, prevent = [f"could not reach GitHub ({error})"], [], False

    lines = [f"## Reviewer rule: `{args.environment}`", ""]
    if problems:
        lines += [f"**Not verified.** {'; '.join(problems)}. The run stops here.", ""]
    else:
        lines += ["**Verified.**", "", "Reviewers: " + ", ".join(reviewers),
                  f"Prevent self-review: {'on' if prevent else 'off'}", ""]
    report = "\n".join(lines) + "\n"
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    if problems:
        print(f"::error::Reviewer rule for {args.environment} not verified: {'; '.join(problems)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
