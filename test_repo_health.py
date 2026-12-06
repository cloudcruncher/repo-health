import unittest
from datetime import datetime, timedelta, timezone

from repo_health import cron_interval, evaluate_workflow, workflow_interval

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=90)


def run(event="schedule", conclusion: str | None = "success", hours_ago=1, status="completed"):
    t = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "event": event,
        "conclusion": conclusion,
        "status": status,
        "created_at": t,
        "html_url": "https://example.test/run",
    }


class CronTest(unittest.TestCase):
    def test_intervals(self):
        self.assertEqual(cron_interval("17 6 * * *"), timedelta(days=1))
        self.assertEqual(cron_interval("30 6 * * 1"), timedelta(days=7))
        self.assertEqual(cron_interval("0 8 3 * *"), timedelta(days=31))
        self.assertEqual(cron_interval("0 */6 * * *"), timedelta(hours=6))
        self.assertEqual(cron_interval("*/15 * * * *"), timedelta(minutes=15))

    def test_workflow_takes_shortest_and_handles_quotes_and_comments(self):
        text = """on:
  schedule:
    - cron: "17 6 * * *"    # daily
    - cron: '0 9 5 * *'
"""
        self.assertEqual(workflow_interval(text), timedelta(days=1))
        self.assertIsNone(workflow_interval("on: push\n"))


class CronEdgeTest(unittest.TestCase):
    def test_review_cases(self):
        self.assertEqual(cron_interval("0 6 */2 * *"), timedelta(days=2))  # 31st->2nd gap is 2d
        self.assertGreater(cron_interval("0 0 1 */3 *"), timedelta(days=90))
        self.assertGreater(cron_interval("0 0 1 1 *"), timedelta(days=364))
        self.assertEqual(cron_interval("0 6,18 * * *"), timedelta(hours=12))
        self.assertEqual(cron_interval("0 6 * * 1-5"), timedelta(days=3))
        self.assertEqual(cron_interval("0 6 1 * 1"), timedelta(days=7))  # dom OR dow
        self.assertEqual(cron_interval("0 6 * * MON"), timedelta(days=7))
        self.assertEqual(cron_interval("0 0 29 2 *"), timedelta(days=4 * 366))

    def test_commented_and_unquoted(self):
        self.assertIsNone(workflow_interval('#    - cron: "0 6 * * *"\n'))
        self.assertEqual(workflow_interval("  schedule: [{ cron: '47 12 * * *' }]  # x\n"), timedelta(days=1))
        self.assertEqual(workflow_interval("    - cron: 0 6 * * 1  # weekly\n"), timedelta(days=7))


class EvaluateTest(unittest.TestCase):
    def ev(self, runs, state="active", created=OLD, interval=timedelta(days=1)):
        return evaluate_workflow("o/r", "wf", state, created, interval, runs, NOW)

    def test_recent_success_ok(self):
        self.assertTrue(self.ev([run(hours_ago=5)]).ok)

    def test_latest_failure_flags(self):
        f = self.ev([run(conclusion="failure"), run(hours_ago=30)])
        self.assertFalse(f.ok)
        self.assertIn("failure", f.detail)

    def test_manual_success_after_failure_recovers(self):
        self.assertTrue(
            self.ev([run("workflow_dispatch"), run(conclusion="failure", hours_ago=3)]).ok
        )

    def test_push_runs_ignored(self):
        self.assertFalse(self.ev([run("push")]).ok)

    def test_cancelled_skipped_and_in_progress_ignored(self):
        runs = [
            run(status="in_progress", conclusion=None),
            run(conclusion="cancelled"),
            run(hours_ago=4),
        ]
        self.assertTrue(self.ev(runs).ok)

    def test_stale_success_flags_after_grace(self):
        self.assertTrue(self.ev([run(hours_ago=24 + 11)]).ok)
        self.assertFalse(self.ev([run(hours_ago=24 + 13)]).ok)

    def test_disabled_flags(self):
        self.assertFalse(self.ev([run()], state="disabled_inactivity").ok)

    def test_new_workflow_pending_then_overdue(self):
        f = self.ev([], created=NOW - timedelta(days=2), interval=timedelta(days=7))
        self.assertTrue(f.ok and f.pending)
        self.assertFalse(
            self.ev([], created=NOW - timedelta(days=9), interval=timedelta(days=7)).ok
        )


class ReportTest(unittest.TestCase):
    def test_keys_and_escaping(self):
        from repo_health import Finding, report
        text = report([Finding("o/r", "a|b", False, "ping @x")], NOW)
        self.assertIn("<!-- problem: o/r / a\\|b -->", text)
        self.assertIn("a\\|b", text)
        self.assertNotIn("@x", text)

if __name__ == "__main__":
    unittest.main()
