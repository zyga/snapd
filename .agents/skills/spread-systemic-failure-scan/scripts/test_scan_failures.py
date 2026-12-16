import json
import tempfile
import unittest
from pathlib import Path

import scan_failures as sf

RAW_LOG = """\
﻿2026-12-16T10:37:59.4131603Z Current runner version: '2.338.2'
2026-12-16T10:40:54.4898189Z Running command: spread openstack:ubuntu-core-24-64:tests/main/revert:remote openstack:ubuntu-core-24-64:tests/main/snap-sign
2026-12-16T11:10:47.0000000Z 2026-12-16 11:10:47 Error executing openstack:ubuntu-core-24-64:tests/main/revert:remote (dec161042-951088) :
2026-12-16T11:10:47.0000001Z -----
2026-12-16T11:10:47.0000002Z + snap refresh --edge test-snapd-tools
2026-12-16T11:10:47.0000003Z error: cannot refresh "test-snapd-tools": pkgproxy is not contacting the store
2026-12-16T11:10:47.0000004Z -----
2026-12-16T11:10:47.0000005Z Debug output for openstack:ubuntu-core-24-64:tests/main/revert:remote :
2026-12-16T11:27:01.5349455Z 2026-12-16 11:27:01 Successful tasks: 303
2026-12-16T11:27:01.5375468Z 2026-12-16 11:27:01 Aborted tasks: 0
2026-12-16T11:27:01.5376000Z 2026-12-16 11:27:01 Skipped tasks: 1
2026-12-16T11:27:01.5377041Z - openstack:ubuntu-core-24-64:tests/main/lxd - Requires snapd .deb files built for testing
2026-12-16T11:27:01.5382802Z 2026-12-16 11:27:01 Failed tasks: 1
2026-12-16T11:27:01.5383000Z - openstack:ubuntu-core-24-64:tests/main/revert:remote
2026-12-16T11:27:01.5384000Z ##[error]Process completed with exit code 1.
2026-12-16T11:27:02.0000000Z [36;1m            echo "GRAFANA FAILED: $line $ACTIONS_URL"[0m
2026-12-16T11:27:02.1008778Z GRAFANA FAILED: executing openstack:ubuntu-core-24-64:tests/main/revert:remote https://github.com/x
"""

GH_VIEW_LOG = """\
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.1821126Z 2026-12-09 03:27:06 Successful tasks: 15
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.1821475Z 2026-12-09 03:27:06 Aborted tasks: 0
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.1825020Z 2026-12-09 03:27:06 Failed tasks: 2
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.1825421Z - openstack:debian-sid-64:tests/nightly/sbuild:all
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.1825906Z - openstack:ubuntu-26.10-64:tests/nightly/prompting-client-integration-tests
spread-nightly / run-spread\tUNKNOWN STEP\t2026-12-09T03:27:06.2060246Z ##[error]Process completed with exit code 1.
"""

MASS_LOG = """\
2026-12-12T03:00:00.0000000Z 2026-12-12 03:00:00 Successful tasks: 2
2026-12-12T03:00:00.0000000Z 2026-12-12 03:00:00 Aborted tasks: 312
2026-12-12T03:00:00.0000000Z 2026-12-12 03:00:00 Failed suite prepare: 1
2026-12-12T03:00:00.0000000Z - openstack:ubuntu-core-24-64:tests/main/
2026-12-12T03:00:00.0000000Z 2026-12-12 03:00:00 Failed tasks: 1
2026-12-12T03:00:00.0000000Z - openstack:ubuntu-core-24-64:tests/main/snap-sign
"""


def src(kind, label, day, job, attempt=1):
    return sf.Source(kind, label, day, "1" + job, job, "spread x / run-spread", attempt)


class TestParse(unittest.TestCase):
    def test_raw_api_log(self):
        log = sf.parse_log(RAW_LOG.splitlines(True))
        self.assertEqual(log.counts["Failed tasks"], 1)
        self.assertEqual(log.counts["Successful tasks"], 303)
        # skipped tasks are not failures
        self.assertEqual(
            log.failed(), {"openstack:ubuntu-core-24-64:tests/main/revert:remote"}
        )
        # the echo line from the workflow script is not a GRAFANA result
        self.assertEqual(len(log.grafana), 1)
        self.assertEqual(
            log.rerun_subset(),
            {
                "openstack:ubuntu-core-24-64:tests/main/revert:remote",
                "openstack:ubuntu-core-24-64:tests/main/snap-sign",
            },
        )
        self.assertIsNone(log.mass_death())

    def test_gh_run_view_log(self):
        log = sf.parse_log(GH_VIEW_LOG.splitlines(True))
        self.assertEqual(
            log.failed(),
            {
                "openstack:debian-sid-64:tests/nightly/sbuild:all",
                "openstack:ubuntu-26.10-64:tests/nightly/prompting-client-integration-tests",
            },
        )

    def test_mass_death(self):
        log = sf.parse_log(MASS_LOG.splitlines(True))
        self.assertIn("312 aborted", log.mass_death())
        self.assertIn("failed suite prepare", log.mass_death())

    def test_long_command_is_not_a_rerun_subset(self):
        sels = " ".join(
            f"openstack:ubuntu-24.04-64:tests/main/t{i}"
            for i in range(sf.MAX_RERUN_SELECTORS + 1)
        )
        log = sf.parse_log([f"Running command: spread {sels}\n"])
        self.assertEqual(log.rerun_subset(), set())

    def test_excerpt(self):
        lines = sf.excerpt(RAW_LOG.splitlines(True), "tests/main/revert:remote")
        text = "\n".join(lines)
        self.assertIn("pkgproxy is not contacting the store", text)
        self.assertNotIn("Debug output", text)


class TestAggregate(unittest.TestCase):
    def setUp(self):
        self.failing = sf.parse_log(RAW_LOG.splitlines(True))
        self.nightly = sf.parse_log(GH_VIEW_LOG.splitlines(True))
        self.mass = sf.parse_log(MASS_LOG.splitlines(True))

    def test_counts_distinct_branches_and_nights(self):
        stats, mass = sf.aggregate(
            [
                (src("pr", "fix/a", "2026-12-16", "1"), self.failing),
                (src("pr", "fix/a", "2026-12-16", "2"), self.failing),
                (src("pr", "fix/b", "2026-12-15", "3"), self.failing),
                (src("nightly", "n", "2026-12-09", "4"), self.nightly),
                (src("nightly", "n", "2026-12-12", "5"), self.mass),
            ]
        )
        st = stats["tests/main/revert:remote"]
        self.assertEqual(st.branches(), {"fix/a", "fix/b"})
        self.assertEqual(st.score(), 4)
        self.assertEqual(len(stats["tests/nightly/sbuild:all"].nights()), 1)
        # failures of a job that died as a whole are not counted
        self.assertNotIn("tests/main/snap-sign", stats)
        self.assertEqual(len(mass), 1)

    def test_rerun_subset_only_for_pr_reruns(self):
        stats, _ = sf.aggregate(
            [(src("pr", "fix/a", "2026-12-16", "1", attempt=2), self.failing)]
        )
        ev = stats["tests/main/snap-sign"].evidence
        self.assertEqual([e.how for e in ev], ["rerun"])
        stats, _ = sf.aggregate(
            [(src("nightly", "n", "2026-12-16", "1", attempt=2), self.failing)]
        )
        self.assertNotIn("tests/main/snap-sign", stats)


class TestReport(unittest.TestCase):
    def test_known_and_ranking(self):
        log = sf.parse_log(RAW_LOG.splitlines(True))
        nightly = sf.parse_log(GH_VIEW_LOG.splitlines(True))
        stats, mass = sf.aggregate(
            [
                (src("pr", "fix/a", "2026-12-16", "1"), log),
                (src("pr", "fix/b", "2026-12-16", "2"), log),
                (src("nightly", "n", "2026-12-09", "3"), nightly),
                (src("nightly", "n", "2026-12-10", "4"), nightly),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            known = Path(tmp) / "known.txt"
            known.write_text("tests/nightly/sbuild:* # fixed by #18192\n\n")
            text = sf.render_report(
                "canonical/snapd", stats, mass, sf.load_known(known)
            )
        candidates, handled = text.split("## Already handled")
        self.assertIn("tests/main/revert:remote", candidates)
        self.assertIn("prompting-client-integration-tests", candidates)
        self.assertNotIn("sbuild", candidates)
        self.assertIn("fixed by #18192", handled)
        self.assertIn("https://github.com/canonical/snapd/actions/runs/11/job/1", text)

    def test_load_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "jobs").mkdir()
            (d / "logs").mkdir()
            (d / "runs.json").write_text(
                json.dumps(
                    [
                        {
                            "databaseId": 7,
                            "kind": "pr",
                            "headBranch": "fix/a",
                            "displayTitle": "t",
                            "createdAt": "2026-12-16T10:00:00Z",
                        }
                    ]
                )
            )
            (d / "jobs" / "7.json").write_text(
                json.dumps(
                    [
                        {
                            "id": 70,
                            "name": "spread uc24 / run-spread",
                            "conclusion": "failure",
                            "run_attempt": 3,
                        },
                        {"id": 71, "name": "unit-tests", "conclusion": "failure"},
                    ]
                )
            )
            (d / "logs" / "70.log").write_text(RAW_LOG)
            jobs = sf.load_session(d)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0][0].attempt, 3)
        self.assertEqual(jobs[0][0].label, "fix/a")


if __name__ == "__main__":
    unittest.main()
