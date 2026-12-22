"""Summarize elapsed time, not the sum of overlapping job durations."""
import argparse
import csv
import json
import re
import statistics
import subprocess
from pathlib import Path

HISTORY = Path(__file__).resolve().parents[1] / "deploy/tests/fixtures/upgrade-replay/history.tsv"
PHASES = ("merge_to_release", "control_to_release", "gate", "ci", "release")


def seconds(value):
    if not re.fullmatch(r"\d+:[0-5]\d:[0-5]\d", value):
        raise ValueError("expected HH:MM:SS")
    h, m, s = map(int, value.split(":"))
    return h * 3600 + m * 60 + s


def history(path=HISTORY):
    with path.open(encoding="utf8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    if not rows or len({r["version"] for r in rows}) != len(rows):
        raise ValueError("empty or duplicate upgrade cohort")
    return rows


def summarize(rows):
    return {p: statistics.median(seconds(r[p]) for r in rows) for p in PHASES}


def compare(before, after):
    result = {"baseline_median_seconds": summarize(before)}
    if after:
        observed = summarize(after)
        result["observed_median_seconds"] = observed
        baseline = result["baseline_median_seconds"]["control_to_release"]
        result["control_to_release_reduction_pct"] = round(100 * (1 - observed["control_to_release"] / baseline), 2)
        result["observations"] = len(after)
        result["within_45_minutes"] = observed["control_to_release"] <= 2700 if len(after) >= 5 else None
    return result


REPOSITORY = "o87110/sub2api-custom-public"


UNASSIGNED = re.compile(
    r"(?:the job was )?not acquired by (?:a )?(?:hosted )?runner"
    r"(?: of type hosted)?(?: even after multiple attempts)?[.]?|"
    r"(?:the job )?could not acquire a hosted runner[.]?|no hosted runner(?: available)?[.]?", re.I)
CAPACITY_NOTICE = re.compile(
    r"Due to capacity constraints, jobs targeting macOS (?:arm64|x64) runners may experience longer queue times[.]?", re.I)


def capacity_failure(run, job, messages, sha):
    return bool(
        re.fullmatch("[0-9a-f]{40}", sha) and run.get("head_sha") == sha
        and run.get("path") == ".github/workflows/backend-ci.yml"
        and run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("head_branch") == "main" and run.get("event") in ("push", "workflow_dispatch")
        and run.get("run_attempt") == 1 and run.get("status") == "completed"
        and run.get("conclusion") in ("failure", "timed_out")
        and job.get("name") == "apple" and job.get("run_id") == run["id"]
        and job.get("head_sha") == sha and job.get("run_attempt") == 1
        and job.get("labels") == ["macos-15-intel"] and job.get("steps") == []
        and job.get("status") == "completed" and not job.get("runner_name") and not job.get("runner_id")
        and job.get("conclusion") in ("failure", "timed_out", "cancelled")
        # A capacity notice also appears on superseded runs. Require an explicit acquisition failure.
        and any(UNASSIGNED.fullmatch(m) for m in messages)
        and all(UNASSIGNED.fullmatch(m) or CAPACITY_NOTICE.fullmatch(m) for m in messages)
    )


def apple_run(run_id, sha, retry):
    def get(path):
        return json.loads(subprocess.check_output(
            ["gh", "api", f"repos/{REPOSITORY}/{path}"], timeout=60))
    path = f"actions/runs/{run_id}"
    run = get(path)
    jobs = get(path + "/attempts/1/jobs?per_page=100")
    if len(jobs["jobs"]) != jobs["total_count"] or run["id"] != run_id:
        raise ValueError("incomplete job inventory")
    job, = [j for j in jobs["jobs"] if j["name"] == "apple"]
    check_id = int(job["check_run_url"].rsplit("/", 1)[1])
    annotations = get(f"check-runs/{check_id}/annotations?per_page=100")
    messages = [a["message"] for a in annotations]
    if len(messages) >= 100 or not capacity_failure(run, job, messages, sha):
        raise ValueError("no confirmed first-attempt hosted runner capacity failure")
    if retry:
        if not capacity_failure(get(path), job, messages, sha) or get("git/ref/heads/main")["object"]["sha"] != sha:
            raise ValueError("run attempt or main changed")
        subprocess.run(["gh", "run", "rerun", str(run_id), "--repo", REPOSITORY,
                        "--job", str(job["id"])], check=True)
    return {"eligible": True, "retry_requested": retry, "job": job["id"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=HISTORY)
    parser.add_argument("--observed", type=Path)
    parser.add_argument("--apple-run", type=int)
    parser.add_argument("--sha", default="")
    parser.add_argument("--retry-apple", action="store_true")
    args = parser.parse_args()
    if args.retry_apple and not args.apple_run:
        parser.error("--retry-apple requires --apple-run")
    if args.apple_run:
        print(json.dumps(apple_run(args.apple_run, args.sha, args.retry_apple)))
        raise SystemExit(0)
    print(json.dumps(compare(history(args.baseline), history(args.observed) if args.observed else []), indent=2))
