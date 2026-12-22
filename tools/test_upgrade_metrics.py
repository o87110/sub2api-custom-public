import unittest

from upgrade_metrics import capacity_failure, REPOSITORY, compare, history, seconds, summarize


class MetricsTests(unittest.TestCase):
    def test_original_five(self):
        rows = history()
        self.assertEqual(5, len(rows))
        self.assertEqual(7811, summarize(rows)["control_to_release"])
        self.assertEqual(0, compare(rows, rows)["control_to_release_reduction_pct"])
        self.assertIsNone(compare(rows, rows[:1])["within_45_minutes"])
        self.assertEqual(1178, summarize(rows)["merge_to_release"])

    def test_invalid_interval(self):
        for value in ("1", "00:78:10", "-1:10:04"):
            with self.assertRaises(ValueError):
                seconds(value)

    def test_only_first_zero_step_capacity_failure(self):
        sha = "a" * 40
        run = dict(id=12, head_sha=sha, path=".github/workflows/backend-ci.yml", head_branch="main",
                   event="push", run_attempt=1, status="completed", conclusion="failure",
                   repository={"full_name": REPOSITORY})
        job = dict(name="apple", run_id=12, head_sha=sha, labels=["macos-15-intel"], steps=[],
                   conclusion="failure", run_attempt=1, status="completed", runner_id=0, runner_name="")
        message = ["The job was not acquired by a hosted runner"]
        self.assertTrue(capacity_failure(run, job, message, sha))
        for change in [dict(steps=[{}]), dict(run_attempt=2), dict(head_sha="b"*40), dict(name="shell")]:
            self.assertFalse(capacity_failure(run, {**job, **change}, message, sha))
        self.assertFalse(capacity_failure(run, job, ["test failed"], sha))

        cancelled = {**job, "conclusion": "cancelled"}
        unassigned = "The job was not acquired by Runner of type hosted even after multiple attempts"
        advisory = "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."
        self.assertTrue(capacity_failure(run, cancelled, [unassigned, advisory], sha))
        self.assertTrue(capacity_failure(run, cancelled, [unassigned], sha))
        for notes in ([], [advisory], ["Canceling since a higher priority waiting request exists", advisory],
                      ["Cancelled by user", unassigned], [unassigned, "test failed"]):
            self.assertFalse(capacity_failure(run, cancelled, notes, sha))
        for change in (dict(steps=[{}]), dict(runner_name="assigned"), dict(runner_id=7),
                       dict(status="queued"), dict(labels=["self-hosted"]), dict(run_attempt=2)):
            self.assertFalse(capacity_failure(run, {**cancelled, **change}, [unassigned], sha))
        for change in (dict(conclusion="cancelled"), dict(head_branch="topic"), dict(event="pull_request"),
                       dict(run_attempt=2), dict(repository={"full_name": "other/repo"})):
            self.assertFalse(capacity_failure({**run, **change}, cancelled, [unassigned], sha))
