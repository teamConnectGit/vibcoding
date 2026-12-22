"""Last check before publishing: the decision is valid and the candidate is still main's head.

Runs after any approval wait, immediately before deploy-pages. Stops the job if
a newer commit has replaced the candidate on main, if GitHub cannot confirm the
head of main, or if the decision is not one this job may publish.

CI: python3 -m ci.publish_guard --candidate "$GITHUB_SHA" --decision "$DECISION"
"""
import argparse
import os
import sys
import urllib.error

from ci.release_gate import _api

ENVIRONMENTS = {"release": "github-pages", "review": "review-required"}


def check(candidate, decision, environment, main_head):
    """Return a list of problems; empty means publishing may go ahead."""
    problems = []
    if decision not in ENVIRONMENTS:
        problems.append(f"decision {decision!r} cannot be published")
    elif environment != ENVIRONMENTS[decision]:
        problems.append(f"environment {environment!r} does not match decision {decision!r}")
    if not main_head:
        problems.append("could not confirm the head of main")
    elif main_head != candidate:
        problems.append(f"main has moved on to {main_head[:12]}; this run's candidate "
                        f"{candidate[:12]} is replaced")
    return problems


def main_head_from_github(api_url, repo, token):
    data = _api(f"{api_url}/repos/{repo}/commits/main", token)
    sha = data.get("sha") if isinstance(data, dict) else None
    return sha if isinstance(sha, str) and len(sha) == 40 else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--candidate", default=os.environ.get("GITHUB_SHA"))
    parser.add_argument("--decision", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    head = None
    if token and args.repo:
        try:
            head = main_head_from_github(os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                                         args.repo, token)
        except (urllib.error.URLError, OSError, ValueError) as error:
            print(f"::warning::Could not read the head of main: {error}")

    problems = check(args.candidate or "", args.decision, args.environment, head)
    if problems:
        print(f"::error::Not publishing: {'; '.join(problems)}")
        return 1
    print(f"Publishing {args.candidate} through {args.environment} (decision: {args.decision}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
