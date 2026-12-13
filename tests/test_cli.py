from __future__ import annotations

import io
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cli import main
from mcp_server import MODES


def release(task, content, mode="standard", rounds=1):
    digest = lambda text: hashlib.sha256(text.encode("utf-8")).hexdigest()
    receipt = {"version": 2, "mode": mode, "run_id": "cli-test", "status": "released",
               "rounds": rounds, "min_rounds": MODES[mode][0], "max_rounds": MODES[mode][1],
               "task_sha256": digest(task), "result_sha256": digest(content),
               "remaining_findings": {"critical": 0, "major": 0, "minor": 0},
               "warnings": [], "limit_reached": False,
               "chain": [{"round": number, "request_id": f"req-{number}",
                          "input_sha256": digest(content), "output_sha256": digest(content),
                          "request_sha256": "c" * 64, "response_sha256": "d" * 64}
                         for number in range(1, rounds + 1)]}
    return {"status": "released", "rounds": rounds, "run_id": "cli-test", "content": content,
            "receipt": receipt}


class CliTests(unittest.TestCase):
    def test_final_appears_only_after_all_rounds(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        def controller(**kwargs):
            self.assertTrue(callable(getattr(kwargs["cancel_event"], "commit", None)))
            self.assertEqual(kwargs["mode"], "standard")
            for i in range(1):
                self.assertEqual(stdout.getvalue(), "")
                print(f"PRIVATE DRAFT {i}")
                kwargs["progress"](f"PRIVATE PHASE {i}")
            return release(kwargs["task"], "Fertig.")
        status = main(["--task", "Schreibe etwas."], stdout=stdout, stderr=stderr, controller=controller)
        self.assertEqual(status, 0)
        self.assertEqual(stdout.getvalue(), "Fertig.\n")
        self.assertIn("1 Prüfrunde.", stderr.getvalue())
        self.assertNotIn("PRIVATE", stdout.getvalue() + stderr.getvalue())

    def test_withholding_and_exceptions_keep_stdout_empty(self):
        def broken(**kwargs):
            raise RuntimeError("PRIVATE DRAFT")
        for controller in (broken, lambda **_: {"status": "withheld", "rounds": 6,
                                              "content": "PRIVATE DRAFT", "receipt": {}}):
            stdout, stderr = io.StringIO(), io.StringIO()
            status = main(["--task", "Text"], stdout=stdout, stderr=stderr, controller=controller)
            self.assertEqual(status, 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertNotIn("PRIVATE", stderr.getvalue())

    def test_file_and_stdin_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            draft, context = Path(directory) / "draft.txt", Path(directory) / "context.txt"
            draft.write_text("Entwurf", encoding="utf-8")
            context.write_text("Vorgaben", encoding="utf-8")
            seen = {}
            def controller(**kwargs):
                seen.update(kwargs)
                return release(kwargs["task"], "Ende")
            status = main(["--draft-file", str(draft), "--context-file", str(context)],
                          stdin=io.StringIO("Auftrag"), stdout=io.StringIO(), stderr=io.StringIO(), controller=controller)
            self.assertEqual(status, 0)
            self.assertEqual((seen["task"], seen["context"], seen["draft"]), ("Auftrag", "Vorgaben", "Entwurf"))

    def test_explicit_modes_are_forwarded(self):
        for mode, count in (("gruendlich", 2), ("streng", 4)):
            seen = []
            def controller(**kwargs):
                seen.append(kwargs["mode"])
                return release(kwargs["task"], "Fertig", mode=mode, rounds=count)
            stdout, stderr = io.StringIO(), io.StringIO()
            status = main(["--task", "Text", "--mode", mode], stdout=stdout,
                          stderr=stderr, controller=controller)
            self.assertEqual(status, 0)
            self.assertEqual(seen, [mode])
            self.assertEqual(stdout.getvalue(), "Fertig\n")

    def test_status_does_not_call_controller(self):
        status = main(["--status"], stdout=io.StringIO(), stderr=io.StringIO(),
                      controller=lambda **_: self.fail("Status must stay local."))
        self.assertEqual(status, 0)

    def test_pilot_is_forwarded_only_as_standard_and_cannot_start_other_modes(self):
        calls = []
        def controller(**kwargs):
            calls.append((kwargs["mode"], kwargs["pilot"]))
            return release(kwargs["task"], "Ende")
        for args, exit_code in ((["--pilot"], 0), (["--pilot", "--mode", "gruendlich"], 2),
                                (["--pilot", "--mode", "streng"], 2)):
            self.assertEqual(main(["--task", "Test"] + args, stdout=io.StringIO(), stderr=io.StringIO(),
                                  controller=controller), exit_code)
        self.assertEqual(calls, [("standard", True)])

    def test_invalid_inputs_fail_before_controller(self):
        for arguments, text in (([], "   "), (["--task", ""], ""),
                                (["--task-file", "/does/not/exist"], "")):
            stdout, stderr = io.StringIO(), io.StringIO()
            status = main(arguments, stdin=io.StringIO(text), stdout=stdout, stderr=stderr,
                          controller=lambda **_: self.fail("Invalid input must not start a model."))
            self.assertEqual(status, 2)
            self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
