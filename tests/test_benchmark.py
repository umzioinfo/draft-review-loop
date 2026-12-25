import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


class BenchmarkTests(unittest.TestCase):
    def test_offline_pilot_actual_cli_entrypoint(self):
        result = subprocess.run([sys.executable, str(ROOT / "benchmark.py")],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["kind"], "scripted_gate_validation_only")
        self.assertEqual(report["model_calls"], 0)
        self.assertEqual((report["passed"], report["total"]), (3, 3))
        rows = {case["id"]: case for case in report["cases"]}
        self.assertNotEqual(rows["release-unsupported"]["a_supplied_draft"],
                            rows["release-unsupported"]["b_scripted_cli_stdout"].strip())
        self.assertEqual(rows["release-already-correct"]["a_supplied_draft"] + "\n",
                         rows["release-already-correct"]["b_scripted_cli_stdout"])
        self.assertEqual(rows["docs-missing-rollout-date"]["cli_exit"], 2)
        self.assertEqual(rows["docs-missing-rollout-date"]["b_scripted_cli_stdout"], "")
        self.assertTrue(all(row["scripted_calls"] == 1 and row["gate_check_passed"]
                            for row in rows.values()))


if __name__ == "__main__":
    unittest.main()
