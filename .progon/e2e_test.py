"""Runs the product e2e harness (scripts/e2e-test.sh) as one progon test.

The harness is a shell script, and progon has no adapter for plain scripts, so
the python adapter runs this file. The harness itself fails when no Playwright
test executed, so a green here means at least one e2e test ran.

Whatever the harness ends with, the Playwright JSON report
(projects/skein-frontend/reports/browser/results.json) is copied to
/work/results/, which progon returns with the run. A harness that leaves no
report fails this test.

The harness output is kept and printed after the unittest result line:
progon reads that line, and interleaved output would hide the verdict.
"""
import os
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT = os.path.join(ROOT, "projects", "skein-frontend", "reports", "browser", "results.json")
RESULTS_DIR = "/work/results"

OUTPUT = []


class E2EHarness(unittest.TestCase):
    def test_e2e_harness(self):
        result = subprocess.run(
            ["bash", "scripts/e2e-test.sh"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        OUTPUT.append(result.stdout)
        exported = os.path.isfile(REPORT)
        if exported:
            os.makedirs(RESULTS_DIR, exist_ok=True)
            shutil.copy2(REPORT, os.path.join(RESULTS_DIR, "results.json"))
        self.assertEqual(result.returncode, 0, "scripts/e2e-test.sh failed")
        self.assertTrue(exported, "the harness left no Playwright report at %s" % REPORT)


if __name__ == "__main__":
    outcome = unittest.main(exit=False)
    sys.stdout.write("".join(OUTPUT))
    sys.exit(0 if outcome.result.wasSuccessful() else 1)
