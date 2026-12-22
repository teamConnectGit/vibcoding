"""Release gate: decide whether a push to main may be released, and who decides.

The rules are enforced here, in code:

* The candidate commit is compared with the last *published* commit: the head of
  the newest successful push-to-main run whose publish job actually succeeded.
  Runs where publishing was skipped (test-only runs, rejected releases) are not
  baselines, so a rejected change keeps showing up until it is reverted or
  published. No trustworthy baseline means a person must review.
* AI review is allowed only when every changed path is one of AI_REVIEWABLE.
  Both sides of renames and copies count, and so do deletions. Any other path
  (api/, db/, tests/, ci/, the workflow itself, ...) requires a person.
* An AI answer can release only a change the code already handed to the AI,
  and only a valid model reply of exactly "auto" for this same comparison.
  A missing key, timeout or invalid reply means a person reviews.

Usage in CI:  python3 -m ci.release_gate --workflow release.yml [--ai-reply FILE]
Local dry run: python3 -m ci.release_gate --candidate HEAD
(without GITHUB_TOKEN no baseline can be found, so the answer is "review").
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

AI_REVIEWABLE = frozenset({
    "frontend/index.html",
    "frontend/style.css",
    "frontend/app.js",
})
PUBLISH_JOB = "Publish to GitHub Pages"
MAX_PAGES = 10


# --- git -------------------------------------------------------------------

def _git(args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True)


def is_ancestor(baseline, candidate, cwd=None):
    """True only if both commits exist and baseline is in candidate's history."""
    return _git(["merge-base", "--is-ancestor", baseline, candidate], cwd).returncode == 0


def parse_name_status(raw):
    """Parse `git diff --name-status -z` output into [(status, [paths])].

    Renames (R) and copies (C) carry two paths, old and new; both are kept.
    """
    tokens = raw.split("\0")
    changes, i = [], 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        width = 2 if status[0] in "RC" else 1
        paths = tokens[i + 1:i + 1 + width]
        if len(paths) != width or not all(paths):
            raise ValueError(f"unexpected git diff output near {status!r}")
        changes.append((status, paths))
        i += 1 + width
    return changes


def changed_paths(baseline, candidate, cwd=None):
    result = _git(["diff", "--name-status", "-z", "-M", "-C", "--no-ext-diff",
                   baseline, candidate, "--"], cwd)
    if result.returncode != 0:
        raise RuntimeError("git diff failed: " + result.stderr.decode("utf-8", "replace").strip())
    return parse_name_status(result.stdout.decode("utf-8", "surrogateescape"))


# --- baseline from the workflow run history ---------------------------------

def find_baseline(runs, jobs_for, publish_job=PUBLISH_JOB):
    """Return the head SHA of the newest run that really published, else None.

    `runs` is newest first; `jobs_for(run_id)` returns that run's jobs.
    """
    for run in runs:
        if (run.get("event") != "push" or run.get("head_branch") != "main"
                or run.get("conclusion") != "success"):
            continue
        if any(job.get("name") == publish_job and job.get("conclusion") == "success"
               for job in jobs_for(run["id"])):
            return run["head_sha"]
    return None


def _api(url, token):
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "release-gate",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def baseline_from_github(api_url, repo, workflow, token, publish_job=PUBLISH_JOB):
    def runs():
        for page in range(1, MAX_PAGES + 1):
            data = _api(f"{api_url}/repos/{repo}/actions/workflows/{workflow}/runs"
                        f"?branch=main&event=push&status=success&per_page=100&page={page}", token)
            batch = data.get("workflow_runs", [])
            yield from batch
            if len(batch) < 100:
                return

    def jobs_for(run_id):
        data = _api(f"{api_url}/repos/{repo}/actions/runs/{run_id}/jobs"
                    "?filter=all&per_page=100", token)
        return data.get("jobs", [])

    return find_baseline(runs(), jobs_for, publish_job)


# --- the decision ----------------------------------------------------------

def _result(decision, decided_by, ai_eligible, reason):
    return {"decision": decision, "decided_by": decided_by,
            "ai_eligible": ai_eligible, "reason": reason}


def validate_reply(reply):
    """Accept exactly {"decision": "auto"|"review", "reason": non-empty string}."""
    if not isinstance(reply, dict) or set(reply) != {"decision", "reason"}:
        raise ValueError("reply must be an object with exactly 'decision' and 'reason'")
    if reply["decision"] not in ("auto", "review"):
        raise ValueError("decision must be 'auto' or 'review'")
    if not isinstance(reply["reason"], str) or not reply["reason"].strip():
        raise ValueError("reason must be a non-empty string")
    return {"decision": reply["decision"], "reason": reply["reason"].strip()}


def decide(changes, baseline_problem=None, ai=None):
    """Combine the code rules with an optional AI review into one decision.

    `ai` is None (no AI review ran) or {"decision", "reason", "source"}, where
    source is "model" for a real model reply and anything else for a fallback.
    decision: "release", "review" (a person must approve) or "skip" (nothing new).
    decided_by: "code" or "ai".
    """
    if baseline_problem:
        return _result("review", "code", False,
                       f"No trustworthy baseline ({baseline_problem}). A person must review.")
    paths = sorted({path for _, pair in changes for path in pair})
    if not paths:
        return _result("skip", "code", False, "Nothing changed since the last published commit.")
    outside = [path for path in paths if path not in AI_REVIEWABLE]
    if outside:
        return _result("review", "code", False,
                       f"{len(outside)} changed path(s) outside the UI files, e.g. {outside[0]}. "
                       "A person must review.")
    if ai is None:
        return _result("review", "code", True,
                       "UI-only change, but no AI review ran. A person must review.")
    if not isinstance(ai, dict) or ai.get("source") != "model":
        note = ai.get("reason") if isinstance(ai, dict) else None
        return _result("review", "code", True,
                       f"UI-only change, but AI review was unavailable ({_clean(str(note or 'no reply'))}). "
                       "A person must review.")
    try:
        reply = validate_reply({"decision": ai.get("decision"), "reason": ai.get("reason")})
    except ValueError as error:
        return _result("review", "code", True,
                       f"UI-only change, but the AI reply was invalid ({error}). A person must review.")
    if reply["decision"] == "auto":
        return _result("release", "ai", True, f"UI-only change approved by AI review: {reply['reason']}")
    return _result("review", "ai", True, f"AI review asked for a person: {reply['reason']}")


def evaluate(candidate, baseline, ai=None, cwd=None):
    if baseline is None:
        problem = "no successful publish found in the workflow history"
    elif not is_ancestor(baseline, candidate, cwd):
        problem = f"published commit {baseline[:12]} is missing or not an ancestor of the candidate"
    else:
        problem = None
    changes = [] if problem else changed_paths(baseline, candidate, cwd)
    return changes, decide(changes, problem, ai)


def load_ai_reply(path, baseline, candidate):
    """Read the AI review step's file. It must cover this exact comparison."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"source": "fallback", "reason": "the AI review step left no reply"}
    except (OSError, ValueError):
        return {"source": "fallback", "reason": "the AI review file is unreadable"}
    if not isinstance(data, dict):
        return {"source": "fallback", "reason": "the AI review file is malformed"}
    if data.get("baseline") != baseline or data.get("candidate") != candidate:
        return {"source": "fallback", "reason": "the AI reviewed a different comparison"}
    return {key: data.get(key) for key in ("decision", "reason", "source")}


# --- reporting -------------------------------------------------------------

def _clean(text):
    return "".join(ch if ch.isprintable() else "?" for ch in text).replace("`", "'")


def summary(candidate, baseline, changes, result):
    lines = [
        "## Release decision",
        "",
        "| | |",
        "|---|---|",
        f"| Published baseline | `{baseline or 'none'}` |",
        f"| Candidate | `{candidate}` |",
        f"| Decision | **{result['decision']}** |",
        f"| Decided by | {result['decided_by']} |",
        f"| AI review allowed | {'yes' if result['ai_eligible'] else 'no'} |",
        f"| Reason | {_clean(result['reason'])} |",
        "",
        f"### Changed paths ({len(changes)})",
        "",
    ]
    if changes:
        for status, paths in changes:
            shown = " → ".join(f"`{_clean(path)}`" for path in paths)
            lines.append(f"- {status} {shown}")
    else:
        lines.append("- none" if baseline else "- not compared: no trustworthy baseline")
    return "\n".join(lines) + "\n"


def _append(path, text):
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--candidate", default=os.environ.get("GITHUB_SHA", "HEAD"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--workflow", default="release.yml")
    parser.add_argument("--publish-job", default=PUBLISH_JOB)
    parser.add_argument("--ai-reply", help="JSON file written by the AI review step")
    parser.add_argument("--no-summary", action="store_true",
                        help="set step outputs only (for the eligibility check)")
    args = parser.parse_args(argv)

    candidate = _git(["rev-parse", "--verify", args.candidate + "^{commit}"]).stdout.decode().strip()
    if not candidate:
        parser.error(f"unknown candidate commit {args.candidate}")

    token = os.environ.get("GITHUB_TOKEN")
    baseline = None
    if token and args.repo:
        api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
        try:
            baseline = baseline_from_github(api_url, args.repo, args.workflow, token, args.publish_job)
        except (urllib.error.URLError, OSError, ValueError) as error:
            print(f"::warning::Could not read the workflow history: {error}", file=sys.stderr)

    ai = load_ai_reply(args.ai_reply, baseline, candidate) if args.ai_reply else None
    changes, result = evaluate(candidate, baseline, ai)
    report = summary(candidate, baseline, changes, result)
    print(report)
    if not args.no_summary:
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), report)
    outputs = {**result, "ai_eligible": str(result["ai_eligible"]).lower(),
               "baseline": baseline or "", "candidate": candidate}
    _append(os.environ.get("GITHUB_OUTPUT"),
            "".join(f"{key}={_clean(str(value))}\n" for key, value in outputs.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
