"""Exercise the handoff example with real CLI/controller and scripted reviews."""

import contextlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cli import main as cli_main
from controller import run_controlled
from demo import scripted_review
from examples.review_to_file import main


class ReviewToFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        examples = Path(__file__).resolve().parents[1] / "examples"
        self.task, self.context, self.draft = [
            self.root / name for name in ("task.txt", "context.txt", "draft.txt")
        ]
        for path in (self.task, self.context, self.draft):
            path.write_bytes((examples / path.name).read_bytes())
        self.target = self.root / "last accepted.txt"
        self.args = [
            "--task-file", str(self.task), "--context-file", str(self.context),
            "--draft-file", str(self.draft), "--output", str(self.target),
        ]
        self.calls = 0

    def review(self, argv, *, stdout):
        def runner(request, stage_dir):
            self.calls += 1
            return scripted_review(request, stage_dir)

        def controller(**kwargs):
            return run_controlled(**kwargs, work_root=self.root / "runs",
                                  runner=runner)

        return cli_main(argv, stdout=stdout, stderr=io.StringIO(),
                        controller=controller)

    def test_released_text_replaces_previous_file(self):
        self.target.write_bytes(b"Previous release\n")
        self.assertEqual(main(self.args, review=self.review), 0)
        self.assertEqual(self.target.read_bytes(),
                         b"Upload PNG and JPEG files up to 20 MB each.\n")
        self.assertEqual(self.calls, 1)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.glob(".draft-review-*")), [])

    def test_released_text_creates_a_new_file(self):
        self.assertFalse(self.target.exists())
        self.assertEqual(main(self.args, review=self.review), 0)
        self.assertEqual(self.target.read_bytes(),
                         b"Upload PNG and JPEG files up to 20 MB each.\n")

    def test_withheld_preserves_last_file_and_does_not_create_new_file(self):
        self.context.write_text("", encoding="utf-8")
        self.target.write_bytes(b"Previous release\n")
        self.assertEqual(main(self.args, review=self.review), 2)
        self.assertEqual(self.target.read_bytes(), b"Previous release\n")
        self.target.unlink()
        self.assertEqual(main(self.args, review=self.review), 2)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.root.glob(".draft-review-*")), [])

    def test_partial_output_on_failure_cannot_replace_the_file(self):
        self.target.write_bytes(b"Previous release\n")
        for code in (2, 130, 1):
            def failed(_argv, *, stdout):
                stdout.write("partial")
                return code
            self.assertEqual(main(self.args, review=failed), code)
            self.assertEqual(self.target.read_bytes(), b"Previous release\n")

    def test_interrupted_review_keeps_last_file(self):
        self.target.write_bytes(b"Previous release\n")

        def interrupted(_argv, *, stdout):
            stdout.write("partial")
            raise KeyboardInterrupt

        self.assertEqual(main(self.args, review=interrupted), 130)
        self.assertEqual(self.target.read_bytes(), b"Previous release\n")

    def test_empty_success_is_not_a_handoff(self):
        self.target.write_bytes(b"Previous release\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args, review=lambda *_a, **_kw: 0), 2)
        self.assertEqual(self.target.read_bytes(), b"Previous release\n")

    def test_output_must_not_alias_inputs(self):
        before = self.draft.read_bytes()
        os.link(self.draft, self.target)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args, review=self.review), 2)
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.draft.read_bytes(), before)
        self.target.unlink()
        self.target.symlink_to(self.draft)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args, review=self.review), 2)
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.draft.read_bytes(), before)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args[:-1] + [str(self.draft)], review=self.review), 2)
        self.assertEqual(self.calls, 0)

    def test_failed_rename_leaves_last_file_and_cleans_stage(self):
        self.target.write_bytes(b"Previous release\n")
        with patch("examples.review_to_file.os.replace", side_effect=OSError), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.args, review=self.review), 2)
        self.assertEqual(self.target.read_bytes(), b"Previous release\n")
        self.assertEqual(list(self.root.glob(".draft-review-*")), [])

    def test_real_script_invalid_input_works_outside_repository(self):
        self.target.write_bytes(b"Previous release\n")
        self.draft.unlink()
        script = Path(__file__).resolve().parents[1] / "examples" / "review_to_file.py"
        run = subprocess.run([sys.executable, str(script), *self.args],
                             cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, b"")
        self.assertIn("Eingabe ungültig".encode(), run.stderr)
        self.assertEqual(self.target.read_bytes(), b"Previous release\n")


if __name__ == "__main__":
    unittest.main()
