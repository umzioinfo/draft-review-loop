#!/usr/bin/env python3
"""Run the paired pilot with scripted reviews only; never call a model."""

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from cli import main as cli_main
from controller import run_controlled


CASE_FILE = Path(__file__).resolve().parent / "benchmarks" / "cases.json"


def evaluate_offline(case):
    """Compare the supplied draft with actual CLI output under the scripted runner."""
    calls = 0

    def scripted_runner(request, _stage_dir):
        nonlocal calls
        calls += 1
        # The content is the fixture's known reference, not a model prediction.
        blocked = case["expected_status"] == "withheld"
        return {
            "request_id": request["request_id"],
            "input_sha256": request["input_sha256"],
            "round": request["round"],
            "content": case["scripted_content"],
            "findings": ([{
                "severity": "major",
                "issue": "No confirmed rollout date in the supplied evidence.",
                "action": "Supply the confirmed rollout date before release.",
            }] if blocked else []),
            "changes": (["Scripted fixture correction."]
                        if case["scripted_content"] != request["current"] else []),
            "needs_more": False,
            "blocked": blocked,
            "summary": "Scripted benchmark fixture; not a model response.",
        }

    with TemporaryDirectory(prefix="draft-review-pilot-") as directory:
        root = Path(directory)
        (root / "context.txt").write_text(case["context"], encoding="utf-8")
        (root / "draft.txt").write_text(case["draft"], encoding="utf-8")

        def offline_controller(**kwargs):
            return run_controlled(**kwargs, work_root=root / "runs",
                                  runner=scripted_runner)

        output, diagnostics = io.StringIO(), io.StringIO()
        start = time.monotonic()
        code = cli_main(
            ["--task", case["task"], "--context-file", str(root / "context.txt"),
             "--draft-file", str(root / "draft.txt"), "--mode", "standard"],
            stdout=output, stderr=diagnostics, controller=offline_controller,
        )
        elapsed = time.monotonic() - start
        wants_release = case["expected_status"] == "released"
        expected_stdout = case["scripted_content"] + "\n" if wants_release else ""
        reason_ok = wants_release or "unresolved_material_findings" in diagnostics.getvalue()
        passed = (code == (0 if wants_release else 2) and
                  output.getvalue() == expected_stdout and calls == 1 and reason_ok)
        return {
            "id": case["id"],
            "a_supplied_draft": case["draft"],
            "b_scripted_cli_stdout": output.getvalue(),
            "expected_status": case["expected_status"],
            "cli_exit": code,
            "scripted_calls": calls,
            "offline_elapsed_seconds": round(elapsed, 6),
            "gate_check_passed": passed,
        }


def offline_report():
    with CASE_FILE.open(encoding="utf-8") as source:
        fixtures = json.load(source)
    if fixtures["schema_version"] != 1:
        raise ValueError("Unsupported fixture schema")
    rows = [evaluate_offline(case) for case in fixtures["cases"]]
    return {
        "suite": fixtures["suite"],
        "kind": "scripted_gate_validation_only",
        "model_calls": 0,
        "passed": sum(row["gate_check_passed"] for row in rows),
        "total": len(rows),
        "cases": rows,
    }


def main():
    report = offline_report()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["total"] and report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
