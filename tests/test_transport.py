"""Transporttests mit einem lokalen CLI-Doppel; keine Modellaufrufe."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_transport import CodexTransport, TransportError, TransportStartupTimeout, _root_settings


FAKE_CODEX = r'''
import json, os, pathlib, subprocess, sys, time
args = sys.argv[1:]
def argument(name):
    return args[args.index(name) + 1]
pathlib.Path("captured.argv.json").write_text(json.dumps(args))
pathlib.Path("captured.env.json").write_text(json.dumps({key: os.environ.get(key) for key in ["CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_PRUEFSCHLEIFE_CHILD"]}))
mode = MODE
if mode == "slow_large_reader": time.sleep(0.35)
request = json.loads(sys.stdin.read().split("\n", 1)[1])
if mode == "silent_start": time.sleep(15)
if mode == "slow_after_start":
    print(json.dumps({"type": "thread.started", "thread_id": "fake-id"}), flush=True)
    time.sleep(0.8)
if mode == "timeout":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pathlib.Path("child.pid").write_text(str(child.pid))
    print("PRIVATE_TIMEOUT_DRAFT", flush=True)
    print("PRIVATE_STDERR", file=sys.stderr, flush=True)
    time.sleep(120)
payload = {
    "request_id": request["request_id"], "input_sha256": request["input_sha256"],
    "round": request["round"], "content": "PRIVATE_MODEL_DRAFT", "findings": [],
    "changes": [], "needs_more": False, "blocked": False, "summary": "Prüfstufe abgeschlossen."
}
if mode == "wrong_binding": payload["round"] = 6
if mode == "slow_large_reader": payload["content"] = str(len(request["context"]))
if mode == "bad_boolean": payload["blocked"] = "false"
if mode == "extra_field": payload["forged"] = True
if mode == "invalid_finding": payload["findings"] = [{"severity": [], "issue": "a", "action": "b"}]
answer = pathlib.Path(argument("--output-last-message"))
answer.write_text("not-json PRIVATE_MODEL_DRAFT" if mode == "malformed" else json.dumps(payload))
if mode == "duplicate_json_field": answer.write_text(json.dumps(payload)[:-1] + ', "blocked": false}')
events = [{"type": "thread.started", "thread_id": "fake-id"}, {"type": "turn.started"}]
if mode == "slow_after_start": events.pop(0)
notice = {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`."}}
if mode in {"startup_notice", "notice_plus_failure"}: events.insert(1, notice)
if mode == "late_notice": events.append(notice)
if mode.startswith("skills_notice"):
    skill = {"type":"item.completed", "item":{"type":"error", "id":"item_1", "message":"Exceeded skills context budget. All skill descriptions were removed and 27 additional skills were not included in the model-visible skills list."}}
    if mode == "skills_notice_altered": skill["item"]["message"] += " Tool ran."
    if mode == "skills_notice_extra_field": skill["item"]["command"] = "forbidden"
    events.insert(1 if mode == "skills_notice_early" else 2, skill)
    if mode == "skills_notice_duplicate": events.append(skill)
    if mode == "skills_notice_plus_tool": events.append({"type":"item.completed","item":{"type":"command_execution"}})
if mode == "fake_notice":
    notice["item"]["message"] += " Authentication failed."
    events.insert(1, notice)
if mode == "startup_error": events.insert(1, {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "Authentication failed."}})
if mode == "notice_plus_failure": events.append({"type": "turn.failed", "error": {"message": "PRIVATE_FAILURE"}})
if mode == "tool": events.append({"type": "item.completed", "item": {"type": "command_execution", "command": "touch /tmp/forbidden", "exit_code": 0}})
if mode == "unknown_tool": events.append({"type": "item.started", "item": {"type": "web_search", "query": "forbidden"}})
if mode == "failure_event": events.append({"type": "turn.failed", "error": {"message": "PRIVATE_ERROR"}})
if mode == "malformed_event":
    print("PRIVATE_NON_JSON_EVENT")
events.append({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(payload if mode != "mismatched_stream" else dict(payload, content="different"))}})
if mode == "multiple_messages": events.append(events[-1])
if mode != "no_completed": events.append({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
if mode == "multiple_turns": events.insert(1, {"type": "turn.started"})
if mode == "misordered": events[0], events[1] = events[1], events[0]
if mode == "duplicate_thread": events.insert(0, events[0])
if mode == "events_after_complete": events.append({"type": "item.started", "item": {"type": "reasoning", "text": "late"}})
for event in events: print(json.dumps(event), flush=True)
print("PRIVATE_STDERR", file=sys.stderr, flush=True)
if mode == "exit_failure": sys.exit(3)
'''


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex transport test ")
        self.base = Path(self.temp.name)
        self.auth_home = self.base / "existing auth home"
        self.auth_home.mkdir()
        (self.auth_home / "config.toml").write_text('model="gpt-6.1-sol"\nmodel_reasoning_effort="ultra"\n')
        self.env = mock.patch.dict(os.environ, {
            "CODEX_HOME": str(self.auth_home), "OPENAI_API_KEY": "fake-secret-never-print",
            "CODEX_API_KEY": "another-fake-secret", "OPENAI_BASE_URL": "https://example.invalid",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.temp.cleanup)
        self.request = {
            "stage": "review", "round": 1, "request_id": "test-request-id",
            "input_sha256": "a" * 64, "task": "Verbessere den kurzen Text.",
            "current": "Erste Fassung", "original": "Erste Fassung", "focus": "Ziel und Annahmen", "context": "",
        }

    def runner(self, mode="success", timeout=5, cancel_event=None, reasoning_effort=None, startup_timeout=None):
        fake = self.base / ("fake codex ' $(touch forbidden) " + mode)
        fake.write_text("#!" + sys.executable + "\nMODE = " + repr(mode) + "\n" + FAKE_CODEX)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        return CodexTransport(codex_bin=str(fake), timeout=timeout, cancel_event=cancel_event,
                              reasoning_effort=reasoning_effort, startup_timeout=startup_timeout)

    def test_slow_reader_receives_complete_large_prompt_and_eof_during_cancellation_polling(self):
        self.request["context"] = "Ä" * 90000
        result = self.runner("slow_large_reader", timeout=3, cancel_event=threading.Event())(
            self.request, self.base / "long prompt")
        self.assertEqual(result["content"], "90000")

    def test_startup_timeout_is_distinct_and_started_turn_can_continue(self):
        stage = self.base / "silent"
        with self.assertRaises(TransportStartupTimeout):
            self.runner("silent_start", timeout=5, startup_timeout=0.35)(self.request, stage)
        info = json.loads((stage / "transport.failure.json").read_text())
        self.assertEqual(info["code"], "startup_timeout")
        self.assertLess(info["elapsed_seconds"], 3)
        runner = self.runner("slow_after_start", timeout=5, startup_timeout=0.45)
        self.assertEqual(runner(self.request, self.base / "started")["round"], 1)

    def test_skill_budget_notice_must_match_content_position_and_item_structure(self):
        result = self.runner("skills_notice")(self.request, self.base / "skills_notice")
        self.assertEqual(result["round"], 1)
        for suffix in ("altered", "extra_field", "early", "duplicate", "plus_tool"):
            mode = "skills_notice_" + suffix
            with self.subTest(mode=mode), self.assertRaises(TransportError):
                self.runner(mode)(self.request, self.base / mode)

    def test_success_is_private_safe_argv_and_oauth_only(self):
        runner = self.runner()
        stage = self.base / "stage ' with spaces $(touch forbidden)"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = runner(self.request, stage)
        self.assertEqual(result["content"], "PRIVATE_MODEL_DRAFT")
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        argv = json.loads((stage / "captured.argv.json").read_text())
        for flag in ["--ignore-user-config", "--ignore-rules", "--ephemeral", "--json", "--skip-git-repo-check"]:
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.1-sol")
        self.assertIn('model_reasoning_effort="ultra"', argv)
        self.assertIn('forced_login_method="chatgpt"', argv)
        self.assertIn('suppress_unstable_features_warning=true', argv)
        self.assertNotIn('tools.view_image=false', argv)
        self.assertIn("shell_tool", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", argv)
        self.assertFalse((stage / "forbidden").exists())
        child_env = json.loads((stage / "captured.env.json").read_text())
        self.assertEqual(child_env["CODEX_HOME"], str(self.auth_home))
        for key in ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"]:
            self.assertIsNone(child_env[key])
        for name in ["transport.stdout.jsonl", "transport.stderr.log", "transport.prompt.txt", "transport.answer.json"]:
            self.assertEqual(stat.S_IMODE((stage / name).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        self.assertFalse((stage / 'transport.failure.json').exists())

    def test_explicit_reasoning_effort_overrides_only_worker_argv(self):
        config = self.auth_home / "config.toml"
        original_config = config.read_bytes()
        for effort in ["medium", "high"]:
            with self.subTest(effort=effort):
                stage = self.base / ("effort " + effort)
                runner = self.runner(reasoning_effort=effort)
                runner(self.request, stage)
                argv = json.loads((stage / "captured.argv.json").read_text())
                self.assertIn('model_reasoning_effort=' + json.dumps(effort), argv)
                self.assertNotIn('model_reasoning_effort="ultra"', argv)
                self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.1-sol")
                self.assertIn('forced_login_method="chatgpt"', argv)
                self.assertEqual(config.read_bytes(), original_config)

    def test_invalid_explicit_reasoning_effort_is_rejected_before_spawn(self):
        fake = self.runner().codex_bin
        for effort in ["invalid", "", True, 1, [], {}]:
            with self.subTest(effort=effort), self.assertRaises(TransportError):
                CodexTransport(codex_bin=fake, reasoning_effort=effort)
        self.assertFalse((self.base / "captured.argv.json").exists())

    def test_fail_closed_for_transport_and_protocol_failures(self):
        for mode in ["exit_failure", "failure_event", "malformed", "malformed_event", "no_completed", "tool", "unknown_tool", "wrong_binding", "multiple_turns", "multiple_messages", "mismatched_stream", "events_after_complete", "bad_boolean", "extra_field", "duplicate_json_field", "misordered", "duplicate_thread", "invalid_finding"]:
            with self.subTest(mode=mode):
                with self.assertRaises(TransportError) as raised:
                    self.runner(mode)(self.request, self.base / ("stage " + mode))
                self.assertNotIn("PRIVATE_", str(raised.exception))
                self.assertNotIn("fake-secret", str(raised.exception))

    def test_only_exact_disabled_host_startup_notice_is_accepted(self):
        stage = self.base / "known startup notice"
        result = self.runner("startup_notice")(self.request, stage)
        self.assertEqual(result["round"], 1)
        self.assertIn("Code Mode is unavailable", (stage / "transport.stdout.jsonl").read_text())
        for mode in ["late_notice", "fake_notice", "startup_error", "notice_plus_failure"]:
            with self.subTest(mode=mode), self.assertRaises(TransportError):
                self.runner(mode)(self.request, self.base / mode)

    @unittest.skipUnless(os.name == "posix", "POSIX-Prozessgruppen erforderlich")
    def test_timeout_kills_owned_process_group_and_hides_output(self):
        stage = self.base / "timeout stage"
        started = time.monotonic()
        with self.assertRaisesRegex(TransportError, "Zeitlimit"):
            # Allow macOS/Python startup under a busy full-suite run. The
            # timeout must exercise a running descendant, not kill the fake
            # CLI before it has had time to create that descendant.
            self.runner("timeout", timeout=2)(self.request, stage)
        self.assertLess(time.monotonic() - started, 6)
        child_pid_path = stage / "child.pid"
        self.assertTrue(child_pid_path.is_file(), "Das CLI-Doppel hat vor dem Zeitlimit keinen Kindprozess gestartet")
        pid = int(child_pid_path.read_text())
        # A dead orphan can briefly remain a zombie before the OS reaps it.
        for _ in range(50):
            state = subprocess_state(pid)
            if state in {None, "Z"}:
                break
            time.sleep(0.02)
        self.assertIn(state, {None, "Z"}, "Ein Kindprozess wurde nicht beendet")
        failure_path = stage / 'transport.failure.json'
        failure = json.loads(failure_path.read_text())
        self.assertEqual(failure['code'], 'timeout')
        self.assertEqual(failure['timeout_seconds'], 2.0)
        self.assertGreaterEqual(failure['elapsed_seconds'], 2.0)
        self.assertIsInstance(failure['exit_code'], int)
        self.assertNotIn('PRIVATE_', failure_path.read_text())
        self.assertNotIn('fake-secret', failure_path.read_text())
        self.assertEqual(stat.S_IMODE(failure_path.stat().st_mode), 0o600)
        self.assertLess(failure_path.stat().st_size, 512)

    def test_process_and_response_failures_have_distinct_private_metadata(self):
        for mode, code in [('exit_failure', 'process_exit'), ('malformed', 'invalid_response')]:
            with self.subTest(mode=mode):
                stage = self.base / ('diagnostic ' + mode)
                with self.assertRaises(TransportError):
                    self.runner(mode)(self.request, stage)
                path = stage / 'transport.failure.json'
                diagnostic = json.loads(path.read_text())
                self.assertEqual(diagnostic['code'], code)
                self.assertEqual(diagnostic['exit_code'], 3 if mode == 'exit_failure' else 0)
                self.assertEqual(set(diagnostic), {'code','timeout_seconds','elapsed_seconds','exit_code'})
                self.assertNotIn('PRIVATE_', path.read_text())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "POSIX-Prozessgruppen erforderlich")
    def test_cancellation_terminates_only_owned_group_without_output(self):
        stage = self.base / "cancel stage"
        cancel_event = threading.Event()
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        def stop_unrelated():
            if unrelated.poll() is None:
                unrelated.terminate()
            unrelated.wait(timeout=3)
        self.addCleanup(stop_unrelated)
        def cancel_after_child_started():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if (stage / "child.pid").is_file():
                    cancel_event.set()
                    return
                time.sleep(0.01)
            cancel_event.set()
        canceller = threading.Thread(target=cancel_after_child_started, daemon=True)
        canceller.start()
        stdout, stderr = io.StringIO(), io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaisesRegex(TransportError, "abgebrochen"):
                self.runner("timeout", timeout=10, cancel_event=cancel_event)(self.request, stage)
        canceller.join(timeout=3)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertIsNone(unrelated.poll(), "Ein fremder Prozess wurde beendet")
        child_pid = int((stage / "child.pid").read_text())
        for _ in range(50):
            state = subprocess_state(child_pid)
            if state in {None, "Z"}:
                break
            time.sleep(0.02)
        self.assertIn(state, {None, "Z"}, "Ein eigener Kindprozess wurde nicht beendet")

    def test_pre_cancelled_request_does_not_create_stage(self):
        event = threading.Event()
        event.set()
        stage = self.base / "pre cancelled stage"
        with self.assertRaisesRegex(TransportError, "abgebrochen"):
            self.runner(cancel_event=event)(self.request, stage)
        self.assertFalse(stage.exists())

    def test_existing_answer_and_symlink_stage_are_rejected(self):
        runner = self.runner()
        stage = self.base / "existing stage"
        stage.mkdir()
        old_answer = stage / "transport.answer.json"
        old_answer.write_text("preserve")
        with self.assertRaises(FileExistsError):
            runner(self.request, stage)
        self.assertEqual(old_answer.read_text(), "preserve")
        linked = self.base / "linked stage"
        linked.symlink_to(stage, target_is_directory=True)
        with self.assertRaises(TransportError):
            runner(self.request, linked)

    def test_refuses_local_custom_profile_and_ambiguous_model(self):
        for content in ['model_provider="ollama"\nmodel="qwen3.8:27b"\n', 'model_provider="my-provider"\n', 'profile="local"\n', 'model="gpt-6.1-sol"\nmodel="gpt-other"\n', '"model"="gpt-6.1-sol"\n', 'model=123\n']:
            with self.subTest(content=content):
                (self.auth_home / "config.toml").write_text(content)
                with self.assertRaises(TransportError):
                    self.runner()

    def test_does_not_read_model_like_prose_as_setting(self):
        config = self.auth_home / "config.toml"
        config.write_text('developer_instructions="""\nmodel="not-a-setting"\n"""\nmodel="gpt-6.1-sol"\n[other]\nmodel="irrelevant"\n')
        self.assertEqual(_root_settings(config), {"model": "gpt-6.1-sol"})

    def test_refuses_invalid_timeout_model_and_stage_before_spawn(self):
        fake = self.runner().codex_bin
        for limit in [0, -1, float("nan"), float("inf"), True, "240"]:
            with self.subTest(limit=limit), self.assertRaises(TransportError):
                CodexTransport(codex_bin=fake, timeout=limit)
        with self.assertRaises(TransportError):
            CodexTransport(codex_bin=fake, model="qwen:27b")
        with self.assertRaises(TransportError):
            self.runner()(dict(self.request, round=0), self.base / "bad stage")


def subprocess_state(pid):
    """Nur ein Testprozess wird gelesen; keine fremden Prozesse verändert."""
    import subprocess
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = result.stdout.strip()
    return state[:1] if state else None


if __name__ == "__main__":
    unittest.main()
