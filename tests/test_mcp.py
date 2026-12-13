from __future__ import annotations

import io
import hashlib
import functools
import os
import json
import queue
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server import MODES, StdioServer, invoke_controller, public_result


def wait_cancel(signal, timeout=5):
    deadline = time.monotonic() + timeout
    while not signal.is_set() and time.monotonic() < deadline:
        threading.Event().wait(0.001)
    return signal.is_set()


class QueuedInput:
    """A live stdin pipe; input stays open while a request is being processed."""
    def __init__(self):
        self.lines = queue.Queue()

    def send(self, message):
        self.lines.put(json.dumps(message) + "\n")

    def readline(self, _limit=-1):
        return self.lines.get(timeout=10)

    def close(self):
        self.lines.put("")


class ObservedOutput:
    def __init__(self):
        self.condition = threading.Condition()
        self.messages = []

    def write(self, value):
        with self.condition:
            self.messages.append(json.loads(value))
            self.condition.notify_all()

    def flush(self):
        pass

    def response(self, request_id):
        with self.condition:
            def find():
                return next((item for item in self.messages if item.get("id") == request_id), None)
            if not self.condition.wait_for(lambda: find() is not None, timeout=5):
                raise AssertionError(f"No response for request {request_id!r}")
            return find()


def initialize(server):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1"},
    }})


def call(server, arguments=None, **extra):
    return server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "pruefe_ergebnis", "arguments": {"task": "Schreibe einen Text."} if arguments is None else arguments,
        **extra,
    }})


def released(*, mode="standard", rounds=1, task="Schreibe einen Text.",
             content="Nur die Endfassung.", **overrides):
    digest = lambda text: hashlib.sha256(text.encode("utf-8")).hexdigest()
    chain = [{"round": number, "request_id": f"req-{number}",
              "input_sha256": digest(content), "output_sha256": digest(content),
              "request_sha256": "c" * 64, "response_sha256": "d" * 64}
             for number in range(1, rounds + 1) if type(rounds) is int]
    return {"status": "released", "rounds": rounds, "run_id": "test-run", "content": content,
            "receipt": {"version": 2, "run_id": "test-run", "status": "released", "rounds": rounds,
                        "mode": mode, "min_rounds": MODES[mode][0], "max_rounds": MODES[mode][1],
                        "task_sha256": digest(task), "result_sha256": digest(content), "chain": chain,
                        "remaining_findings": {"critical": 0, "major": 0, "minor": 0},
                        "warnings": [], "limit_reached": False}, **overrides}


class McpTests(unittest.TestCase):
    def start_live_server(self, controller):
        source, output = QueuedInput(), ObservedOutput()
        server = StdioServer(output, controller)
        errors = []
        def serve():
            try:
                server.serve(source)
            except BaseException as error:
                errors.append(type(error).__name__)
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        source.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "live-test", "version": "1"}}})
        output.response(1)
        return source, output, server, worker, errors

    @staticmethod
    def review_request(request_id):
        return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {
            "name": "pruefe_ergebnis", "arguments": {"task": "Text"}}}

    def test_initialize_tools_and_local_status_do_not_call_controller(self):
        def forbidden(**kwargs):
            self.fail("Status must not start a model.")
        server = StdioServer(io.StringIO(), forbidden)
        hello = initialize(server)["result"]
        self.assertEqual(hello["protocolVersion"], "2025-03-26")
        self.assertIn("instructions", hello)
        tools = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual({tool["name"] for tool in tools["result"]["tools"]}, {"pruefe_ergebnis", "status"})
        result = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "status"}})
        status = result["result"]["structuredContent"]
        self.assertFalse(status["model_call"])
        self.assertEqual((status["version"], status["default_mode"], status["min_rounds"], status["max_rounds"]),
                         ("1.2.0", "standard", 1, 2))
        self.assertTrue(status["strict_available"])
        self.assertEqual({name: value["budget_seconds"] for name, value in status["modes"].items()},
                         {"standard": 360, "gruendlich": 180, "streng": 600})
        self.assertEqual(status["modes"]["standard"]["startup_timeout_seconds"], 25)
        self.assertEqual(status["modes"]["standard"]["cli_pilot_budget_seconds"], 60)
        for name in ("gruendlich", "streng"):
            self.assertNotIn("startup_timeout_seconds", status["modes"][name])
        schema = tools["result"]["tools"][0]["inputSchema"]
        self.assertEqual(schema["properties"]["mode"]["enum"], list(MODES))
        self.assertEqual(schema["properties"]["mode"]["default"], "standard")

    def test_only_released_final_is_returned_after_controller_finishes(self):
        output = io.StringIO()
        def controller(**kwargs):
            for i in range(1):
                self.assertEqual(output.getvalue(), "")
                print(f"PRIVATE DRAFT {i}")
                kwargs["progress"](f"PRIVATE PHASE {i}")
            return released()
        server = StdioServer(output, controller)
        initialize(server)
        result = call(server)["result"]
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result["structuredContent"]["content"], "Nur die Endfassung.")
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_progress_contains_no_controller_text(self):
        output = io.StringIO()
        def controller(**kwargs):
            for i in range(2):
                kwargs["progress"](f"SECRET DRAFT {i}")
            return released(rounds=2)
        server = StdioServer(output, controller)
        initialize(server)
        response = call(server, _meta={"progressToken": "p"})
        notifications = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(notifications), 2)
        self.assertTrue(all(n["method"] == "notifications/progress" for n in notifications))
        self.assertEqual([n["params"]["progress"] for n in notifications], [1, 2])
        self.assertNotIn("SECRET", output.getvalue())
        self.assertEqual(response["result"]["structuredContent"]["rounds"], 2)

    def test_withheld_cannot_expose_even_accidentally_returned_draft(self):
        server = StdioServer(io.StringIO(), lambda **_: {
            "status": "withheld", "rounds": 4, "content": "PRIVATE DRAFT",
            "draft": "PRIVATE DRAFT", "reason": "PRIVATE DRAFT", "receipt": {"draft": "PRIVATE DRAFT"},
        })
        initialize(server)
        result = call(server)["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["status"], "withheld")
        self.assertNotIn("content", result["structuredContent"])
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_protected_suffix_error_keeps_safe_diagnostic_without_content(self):
        result = public_result({"status": "withheld", "rounds": 1,
                                "error_code": "invalid_protected_suffix", "content": "PRIVATE DRAFT"})
        self.assertEqual(result["error_code"], "invalid_protected_suffix")
        self.assertNotIn("content", result)

    def test_early_or_invalid_release_is_withheld(self):
        for count in (0, 3, 7, True, "4"):
            with self.subTest(rounds=count):
                value = released()
                value["rounds"] = count
                result = public_result(value)
                self.assertEqual(result["status"], "withheld")
                self.assertNotIn("content", result)
        for mode, counts in (("standard", (1, 2)), ("gruendlich", (2,)), ("streng", (4, 5, 6))):
            for count in counts:
                with self.subTest(mode=mode, rounds=count):
                    self.assertEqual(public_result(released(mode=mode, rounds=count))["status"], "released")

    def test_controller_exception_is_closed_without_sensitive_details(self):
        def broken(**kwargs):
            print("PRIVATE DRAFT")
            raise RuntimeError("PRIVATE DRAFT")
        server = StdioServer(io.StringIO(), broken)
        initialize(server)
        result = call(server)
        self.assertEqual(result["result"]["structuredContent"]["status"], "withheld")
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_malformed_requests_and_arguments_do_not_start_run(self):
        def forbidden(**kwargs):
            self.fail("Malformed requests must not start a model.")
        server = StdioServer(io.StringIO(), forbidden)
        self.assertEqual(call(server)["error"]["code"], -32002)
        initialize(server)
        for args in ({}, {"task": ""}, {"task": "   "}, {"task": 5}, {"task": "x", "draft": ""},
                     {"task": "x", "work_root": "/tmp"}, {"task": "x", "mode": "fast"},
                     {"task": "x", "mode": []}, []):
            with self.subTest(arguments=args):
                self.assertEqual(call(server, args)["error"]["code"], -32602)
        self.assertEqual(call(server, _meta={"progressToken": {}})["error"]["code"], -32602)
        self.assertEqual(server.handle({"jsonrpc": "2.0", "id": None, "method": "tools/call",
            "params": {"name": "pruefe_ergebnis", "arguments": {"task": "x"}}})["error"]["code"], -32600)
        self.assertEqual(server.handle({"jsonrpc": "2.0", "id": 3, "method": "unknown"})["error"]["code"], -32601)

    def test_notifications_never_start_models_or_receive_replies(self):
        server = StdioServer(io.StringIO(), lambda **_: self.fail("No notification model call."))
        initialize(server)
        for method in ("notifications/initialized", "notifications/cancelled", "tools/call", "unknown"):
            self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": method,
                                             "params": {"name": "pruefe_ergebnis", "arguments": {"task": "x"}}}))

    def test_stdio_has_one_json_object_per_line_and_no_chatter(self):
        source = io.StringIO("not JSON\n" + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n")
        output = io.StringIO()
        StdioServer(output).serve(source)
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 7, "result": {}})

    def test_receipt_retains_hash_metadata_but_rejects_arbitrary_text(self):
        value = released()
        value["receipt"]["chain"][0]["draft"] = "PRIVATE DRAFT"
        value["receipt"]["remaining_findings"].update(minor=1, text="PRIVATE DRAFT")
        value["receipt"]["raw_output"] = "PRIVATE DRAFT"
        value["receipt"]["warnings"] = ["PRIVATE DRAFT", "unchanged_content_claim_normalized"]
        result = public_result(value)
        self.assertEqual(result["receipt"]["chain"][0]["request_id"], "req-1")
        self.assertEqual(result["receipt"]["chain"][0]["request_sha256"], "c" * 64)
        self.assertEqual(result["receipt"]["chain"][0]["response_sha256"], "d" * 64)
        self.assertEqual(result["receipt"]["warnings"], ["unchanged_content_claim_normalized"])
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_receipt_policy_binding_and_integrity_fail_closed(self):
        mutations = [
            lambda value: value.update(receipt={}),
            lambda value: value["receipt"].update(version=1),
            lambda value: value["receipt"].update(mode="gruendlich"),
            lambda value: value["receipt"].update(mode=[]),
            lambda value: value["receipt"].update(min_rounds=0),
            lambda value: value["receipt"].update(max_rounds=6),
            lambda value: value["receipt"].update(rounds=2),
            lambda value: value["receipt"].update(run_id="another-run"),
            lambda value: value["receipt"].update(status="withheld"),
            lambda value: value["receipt"].update(result_sha256="b" * 64),
            lambda value: value["receipt"].update(chain=[]),
            lambda value: value["receipt"]["chain"][0].update(round=2),
            lambda value: value["receipt"]["remaining_findings"].update(major=1),
        ]
        for mutate in mutations:
            value = released()
            mutate(value)
            with self.subTest(mutation=mutate):
                result = public_result(value)
                self.assertEqual(result["status"], "withheld")
                self.assertNotIn("content", result)
        value = released(rounds=2)
        value["receipt"]["chain"][1]["input_sha256"] = "a" * 64
        self.assertEqual(public_result(value)["status"], "withheld")

    def test_mode_is_forwarded_and_bound_to_request(self):
        for mode, count in (("standard", 1), ("gruendlich", 2), ("streng", 4)):
            seen = []
            def controller(**kwargs):
                seen.append(kwargs["mode"])
                return released(mode=mode, rounds=count, task=kwargs["task"])
            result = invoke_controller("Auftrag", mode=mode, controller=controller)
            self.assertEqual(result["status"], "released")
            self.assertEqual(seen, [mode])
        result = invoke_controller("Auftrag", controller=lambda **_: released(mode="streng", rounds=4, task="Auftrag"))
        self.assertEqual(result["status"], "withheld")
        result = invoke_controller("Anderer Auftrag", controller=lambda **_: released())
        self.assertEqual(result["status"], "withheld")

    def test_real_core_receipts_cross_adapter_without_model_calls(self):
        from controller import run_controlled
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "empty-home")}):
                for mode, count in (("standard", 1), ("gruendlich", 2), ("streng", 4)):
                    requests = []
                    def runner(request, _path):
                        requests.append(request)
                        return {"request_id": request["request_id"], "input_sha256": request["input_sha256"],
                                "round": request["round"], "content": request["current"],
                                "findings": [], "changes": ["Unzutreffende Änderungsnotiz"],
                                "needs_more": mode != "streng", "blocked": False, "summary": "Fertig"}
                    controller = functools.partial(run_controlled, work_root=root / mode, runner=runner)
                    result = invoke_controller("Auftrag", draft="Vollständiger Entwurf", mode=mode,
                                               controller=controller)
                    with self.subTest(mode=mode):
                        self.assertEqual(result["status"], "released", result)
                        self.assertEqual(result["rounds"], count)
                        self.assertEqual(result["receipt"]["version"], 2)
                        self.assertEqual(result["receipt"]["mode"], mode)
                        self.assertEqual(len(requests), count)
                        self.assertIn("unchanged_content_claim_normalized", result["receipt"]["warnings"])
                        self.assertEqual(result["content"], "Vollständiger Entwurf")
    def test_only_safe_error_codes_are_public(self):
        safe = public_result({"status": "withheld", "error_code": "wrong_binding"})
        self.assertEqual(safe["error_code"], "wrong_binding")
        unsafe = public_result({"status": "withheld", "error_code": "PRIVATE DRAFT"})
        self.assertEqual(unsafe["error_code"], "invalid_release_envelope")
        self.assertNotIn("PRIVATE", json.dumps(unsafe))

    def test_running_request_accepts_cancellation_and_suppresses_late_release(self):
        entered, cancelled = threading.Event(), threading.Event()
        def controller(**kwargs):
            entered.set()
            self.assertTrue(callable(getattr(kwargs["cancel_event"], "commit", None)))
            if wait_cancel(kwargs["cancel_event"]):
                cancelled.set()
            kwargs["progress"]("PRIVATE AFTER CANCELLATION")
            return released(content="PRIVATE LATE FINAL")
        source, output, server, worker, errors = self.start_live_server(controller)
        try:
            request = self.review_request(10)
            request["params"]["_meta"] = {"progressToken": "p"}
            source.send(request)
            self.assertTrue(entered.wait(5))
            source.send({"jsonrpc": "2.0", "id": 11, "method": "ping"})
            self.assertEqual(output.response(11)["result"], {})
            source.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}})
            self.assertTrue(cancelled.wait(5))
            result = output.response(10)["result"]["structuredContent"]
            self.assertEqual(result["status"], "withheld")
            self.assertEqual(result["error_code"], "interrupted")
            self.assertNotIn("content", result)
            self.assertNotIn("PRIVATE", json.dumps(output.messages))
            self.assertFalse(any(item.get("method") == "notifications/progress" for item in output.messages))
        finally:
            source.close()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(server._active)

    def test_second_simultaneous_review_is_busy_without_second_controller_call(self):
        entered = threading.Event()
        calls = []
        def controller(**kwargs):
            calls.append(kwargs["task"])
            entered.set()
            wait_cancel(kwargs["cancel_event"])
            return released()
        source, output, server, worker, errors = self.start_live_server(controller)
        try:
            source.send(self.review_request(10))
            self.assertTrue(entered.wait(5))
            source.send(self.review_request(12))
            self.assertEqual(output.response(12)["error"]["code"], -32001)
            self.assertEqual(len(calls), 1)
            source.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}})
            self.assertEqual(output.response(10)["result"]["structuredContent"]["status"], "withheld")
        finally:
            source.close()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_client_disconnect_cancels_and_joins_the_owned_job(self):
        entered, cleaned = threading.Event(), threading.Event()
        def controller(**kwargs):
            entered.set()
            if wait_cancel(kwargs["cancel_event"]):
                cleaned.set()
            return released(content="PRIVATE DISCONNECTED FINAL")
        source, output, server, worker, errors = self.start_live_server(controller)
        try:
            source.send(self.review_request(10))
            self.assertTrue(entered.wait(5))
        finally:
            source.close()
            worker.join(5)
        self.assertTrue(cleaned.is_set())
        self.assertFalse(worker.is_alive())
        self.assertIsNone(server._active)
        self.assertEqual(errors, [])
        self.assertNotIn("PRIVATE", json.dumps(output.messages))

    def test_cancellation_of_another_request_does_not_cancel_owned_job(self):
        entered = threading.Event()
        seen = []
        def controller(**kwargs):
            seen.append(kwargs["cancel_event"])
            entered.set()
            wait_cancel(kwargs["cancel_event"])
            return released()
        source, output, server, worker, errors = self.start_live_server(controller)
        try:
            source.send(self.review_request(10))
            self.assertTrue(entered.wait(5))
            source.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 999}})
            source.send({"jsonrpc": "2.0", "id": 11, "method": "ping"})
            output.response(11)
            self.assertFalse(seen[0].is_set())
        finally:
            source.close()
            worker.join(5)
        self.assertTrue(seen[0].is_set())
        self.assertEqual(errors, [])

    def test_real_stdio_process_can_initialize_and_return_status_without_models(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "subprocess-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "status"}},
        ]
        process = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "mcp_server.py")],
                                 input="".join(json.dumps(item) + "\n" for item in messages),
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(process.stderr, "")
        responses = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual([item["id"] for item in responses], [1, 2])
        self.assertFalse(responses[-1]["result"]["structuredContent"]["model_call"])


if __name__ == "__main__":
    unittest.main()
