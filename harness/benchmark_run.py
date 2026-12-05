"""Verify the GitHub identity of a completed benchmark attempt."""

import json
import re
import subprocess


def github(*arguments):
    return subprocess.check_output(["gh", *arguments])


def completed_attempt(repository, run_id, attempt, *, request=github):
    if any(not re.fullmatch(r"[1-9]\d*", value, re.ASCII) for value in (run_id, attempt)):
        raise ValueError("Provide numeric run ID and attempt")
    run = json.loads(request("api", f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}"))
    if (
        str(run["id"]) != run_id
        or str(run["run_attempt"]) != attempt
        or run["path"] != ".github/workflows/benchmark.yml"
        or run["event"] != "workflow_dispatch"
        or run["head_branch"] != "main"
        or run["head_repository"]["full_name"] != repository
        or run["status"] != "completed"
        or not re.fullmatch(r"[0-9a-f]{40}", run["head_sha"])
    ):
        raise ValueError("Select a completed attempt of the Benchmark workflow on main")
    return run
