"""Check the reviewed run and current Git refs before any registry write."""
import json
import os
import re
import subprocess


def parse_inputs(tag, reviewed_run):
    if not re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag):
        raise ValueError("Use a stable release tag such as v2.3.0.")
    if not re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", reviewed_run):
        raise ValueError("Copy the run ID and attempt from the Release checks summary.")
    return tuple(map(int, reviewed_run.split("/")))


def validate_run(run, workflow_id, repository, sha, run_id, attempt):
    expected = {
        "id": run_id, "run_attempt": attempt, "head_branch": "main", "head_sha": sha,
        "workflow_id": workflow_id, "status": "completed", "conclusion": "success",
    }
    if any(run.get(k) != v for k, v in expected.items()):
        raise ValueError("Only the reviewed, successful main run for this commit qualifies.")
    if run["head_repository"]["full_name"] != repository or run["event"] not in {"push", "workflow_dispatch"}:
        raise ValueError("Pull requests and runs from other repositories cannot be promoted.")


def validate_refs(output, tag, sha):
    refs = dict(line.split()[::-1] for line in output.splitlines())
    ref = "refs/tags/" + tag
    if refs.get("refs/heads/main") != sha or refs.get(ref + "^{}", refs.get(ref)) != sha:
        raise ValueError("Current main and the release tag must both point to the tested commit.")


def main():
    env = os.environ
    if env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise ValueError("Promotion requires a manual run on main.")
    tag = env["RELEASE_TAG"]
    run_id, attempt = parse_inputs(tag, env["REVIEWED_RUN"])
    repo, sha = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]

    def action_api(path):
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/actions/{path}"]))

    workflow = action_api("workflows/docker.yml")
    validate_run(action_api(f"runs/{run_id}"), workflow["id"], repo, sha, run_id, attempt)
    refs = subprocess.check_output(
        ["git", "ls-remote", "origin", "refs/heads/main", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
        text=True,
    )
    validate_refs(refs, tag, sha)
    print(f"Verified {repo} {sha} at {tag} against run {run_id}/{attempt}.")


if __name__ == "__main__":
    main()
