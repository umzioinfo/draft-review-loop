import copy
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest import mock

from controller import run_controlled


class ScriptedRunner:
    def __init__(self, root, until=4, blocked=False, mutate=None, fail_at=None):
        self.root = root
        self.until = until
        self.blocked = blocked
        self.mutate = mutate
        self.fail_at = fail_at
        self.requests = []

    def __call__(self, request, stage_dir):
        # No result file may exist during ANY model invocation, including round 6.
        assert not (stage_dir.parent / "freigabe.json").exists()
        self.requests.append(copy.deepcopy(request))
        if request["round"] == self.fail_at:
            raise RuntimeError("PRIVATE_DRAFT must never reach caller")
        content = "Erster Entwurf" if request["stage"] == "draft" else "Fassung " + str(request["round"])
        value = {
            "request_id": request["request_id"],
            "input_sha256": request["input_sha256"],
            "round": request["round"],
            "content": content,
            "findings": ([{"severity": "critical", "issue": "PRIVATE_DRAFT", "action": "Beleg fehlt"}]
                         if self.blocked else []),
            "changes": ["Konkrete Verbesserung"] if request["stage"] == "review" else [],
            "needs_more": request["round"] < self.until,
            "blocked": self.blocked,
            "summary": "Prüfung beendet",
        }
        if self.mutate:
            self.mutate(value, request)
        return value


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "runs"

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, **kwargs):
        runner = ScriptedRunner(self.root, **kwargs)
        result = run_controlled("Erstelle einen kurzen Text.", draft="Ausgangstext", work_root=self.root, runner=runner, mode='streng')
        return result, runner

    def assert_withheld(self, result):
        self.assertEqual(result["status"], "withheld")
        self.assertNotIn("content", result)
        self.assertNotIn("PRIVATE_DRAFT", json.dumps(result))
        self.assertEqual(list(self.root.rglob("freigabe.json")), [])

    def test_four_mandatory_rounds_even_when_first_is_ready(self):
        result, runner = self.run_with(until=0)
        self.assertEqual(result["status"], "released")
        self.assertEqual([r["round"] for r in runner.requests], [1, 2, 3, 4])
        self.assertEqual(result["content"], "Fassung 4")
        self.assertEqual(result["rounds"], 4)
        self.assertEqual(len(list(self.root.rglob("freigabe.json"))), 1)

    def test_fifth_round_only_if_still_requested(self):
        result, runner = self.run_with(until=5)
        self.assertEqual(result["rounds"], 5)
        self.assertEqual(result["content"], "Fassung 5")
        self.assertEqual(len(runner.requests), 5)

    def test_sixth_round_and_hard_upper_limit(self):
        result, runner = self.run_with(until=99)
        self.assertEqual(result["status"], "released")
        self.assertEqual(result["rounds"], 6)
        self.assertTrue(result["receipt"]["limit_reached"])
        self.assertEqual(len(runner.requests), 6)

    def test_unresolved_critical_issue_never_released(self):
        result, runner = self.run_with(blocked=True)
        self.assert_withheld(result)
        self.assertEqual(len(runner.requests), 6)

    def test_unresolved_major_issue_never_released(self):
        def mutate(v, r):
            v["findings"] = [{"severity": "major", "issue": "Wichtige Lücke", "action": "Beheben"}]
            v["needs_more"] = False
        result, runner = self.run_with(mutate=mutate)
        self.assert_withheld(result)
        self.assertEqual(len(runner.requests), 6)

    def test_failure_midway_does_not_publish_any_partial_answer(self):
        result, runner = self.run_with(fail_at=3)
        self.assert_withheld(result)
        self.assertEqual(len(runner.requests), 3)

    def test_envelope_cannot_claim_a_later_round(self):
        result, runner = self.run_with(mutate=lambda v, r: v.update(round=4))
        self.assert_withheld(result)
        self.assertEqual(len(runner.requests), 1)

    def test_stale_input_hash_is_rejected(self):
        result, _ = self.run_with(mutate=lambda v, r: v.update(input_sha256="0" * 64))
        self.assert_withheld(result)

    def test_replayed_request_id_is_rejected(self):
        result, _ = self.run_with(mutate=lambda v, r: v.update(request_id="old-request"))
        self.assert_withheld(result)

    def test_invalid_types_and_blank_answer_fail_closed(self):
        cases = [{"content": "  "}, {"needs_more": "false"}, {"blocked": 0}, {"round": True},
                 {"findings": ["unstructured"]}, {"extra": "untrusted"}, {"summary": ""}]
        for change in cases:
            with self.subTest(change=change):
                result, _ = self.run_with(mutate=lambda v, r: v.update(change))
                self.assert_withheld(result)

    def test_no_change_is_allowed_and_false_improvement_claim_is_normalized(self):
        def unchanged(v, r):
            v["content"] = r["current"]
            v["changes"] = []
        result, _ = self.run_with(mutate=unchanged)
        self.assertEqual(result["status"], "released")
        self.assertEqual(result["content"], "Ausgangstext")
        self.root = Path(self.tmp.name) / "next-runs"
        result, _ = self.run_with(mutate=lambda v, r: v.update(content=r["current"]))
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['content'], 'Ausgangstext')
        self.assertIn('unchanged_content_claim_normalized', result['receipt']['warnings'])

    def test_each_round_receives_previous_revision_and_original(self):
        result, runner = self.run_with()
        self.assertEqual([r["current"] for r in runner.requests],
                         ["Ausgangstext", "Fassung 1", "Fassung 2", "Fassung 3"])
        self.assertTrue(all(r["original"] == "Ausgangstext" for r in runner.requests))
        self.assertEqual(len({r["request_id"] for r in runner.requests}), 4)
        for entry, request in zip(result["receipt"]["chain"], runner.requests):
            self.assertEqual(entry["input_sha256"], hashlib.sha256(request["current"].encode()).hexdigest())

    def test_draft_is_generated_before_four_reviews_and_never_exposed(self):
        runner = ScriptedRunner(self.root)
        result = run_controlled("Kurzer Text", work_root=self.root, runner=runner, mode='streng')
        self.assertEqual([r["round"] for r in runner.requests], [0, 1, 2, 3, 4])
        self.assertEqual(result["content"], "Fassung 4")

    def test_audit_contains_chain_but_no_draft_text(self):
        result, runner = self.run_with()
        receipt = result["receipt"]
        self.assertEqual(receipt["min_rounds"], 4)
        self.assertEqual(receipt["max_rounds"], 6)
        self.assertEqual(len(receipt["chain"]), 4)
        self.assertNotIn("Ausgangstext", json.dumps(receipt))
        run_dir = self.root / result["run_id"]
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((run_dir / "receipt.json").stat().st_mode), 0o600)

    def test_empty_task_does_not_start_model(self):
        runner = ScriptedRunner(self.root)
        result = run_controlled(" ", work_root=self.root, runner=runner)
        self.assert_withheld(result)
        self.assertEqual(len(runner.requests), 0)

    def test_interruption_releases_nothing(self):
        def interrupted(request, path):
            raise KeyboardInterrupt()
        result = run_controlled("Text", draft="Entwurf", work_root=self.root, runner=interrupted)
        self.assert_withheld(result)

    def test_atomic_commit_failure_leaves_no_released_file_or_receipt(self):
        import controller
        original_link = controller.os.link
        def fail_commit(src, dst):
            if Path(dst).name == "freigabe.json":
                raise OSError("PRIVATE_DRAFT disk full")
            return original_link(src, dst)
        with mock.patch("controller.os.link", side_effect=fail_commit):
            result, _ = self.run_with()
        self.assert_withheld(result)
        saved = json.loads((self.root / result["run_id"] / "receipt.json").read_text())
        self.assertEqual(saved["status"], "withheld")

    def test_tampered_prior_review_metadata_is_detected(self):
        runner = ScriptedRunner(self.root)
        def tamper(request, path):
            value = runner(request, path)
            if request["round"] == 4:
                previous = path.parent / "round-01" / "validated.json"
                data = json.loads(previous.read_text())
                data["blocked"] = True
                previous.write_text(json.dumps(data))
            return value
        result = run_controlled("Text", draft="Entwurf", work_root=self.root, runner=tamper, mode='streng')
        self.assert_withheld(result)

    def test_cancel_event_prevents_late_release(self):
        event = threading.Event()
        runner = ScriptedRunner(self.root)
        def cancelling(request, path):
            value = runner(request, path)
            if request["round"] == 4:
                event.set()
            return value
        result = run_controlled("Text", draft="Entwurf", work_root=self.root,
                                runner=cancelling, cancel_event=event, mode='streng')
        self.assert_withheld(result)

    def test_cancel_while_preparing_commit_does_not_commit(self):
        import controller
        token = controller.CancellationToken()
        real_write = controller._write
        def cancel_before_write(path, data, commit=None):
            if path.name == "freigabe.json":
                token.set()
            return real_write(path, data, commit=commit)
        with mock.patch("controller._write", side_effect=cancel_before_write):
            runner = ScriptedRunner(self.root)
            result = run_controlled("Text", draft="Entwurf", work_root=self.root,
                                    runner=runner, cancel_event=token)
        self.assert_withheld(result)

    def test_cleanup_failure_does_not_reverse_committed_release(self):
        import controller
        real_link = controller.os.link
        real_unlink = Path.unlink
        committed_pending = []
        def capture_link(src, dst):
            result = real_link(src, dst)
            if Path(dst).name == "freigabe.json":
                committed_pending.append(str(src))
            return result
        def fail_pending_cleanup(path, *args, **kwargs):
            if str(path) in committed_pending:
                raise OSError("Cleanup unavailable")
            return real_unlink(path, *args, **kwargs)
        with mock.patch("controller.os.link", side_effect=capture_link), mock.patch.object(Path, "unlink", fail_pending_cleanup):
            result, _ = self.run_with()
        self.assertEqual(result["status"], "released")
        commit = json.loads((self.root / result["run_id"] / "freigabe.json").read_text())
        self.assertEqual(commit["receipt"]["status"], "released")
        self.assertEqual(commit["content"], result["content"])


if __name__ == "__main__":
    unittest.main()
