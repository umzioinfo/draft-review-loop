#!/usr/bin/env python3
"""Small, dependency-free MCP stdio adapter for the controlled review loop.

Only protocol messages go to stdout. The controller's intermediate answers are
never tool results; even accidental prints from it are captured and discarded.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import sys
import threading
from typing import Any, Callable, Protocol, TextIO

from controller import CancellationToken, POLICIES, STANDARD_STARTUP_SECONDS, STANDARD_PILOT_SECONDS


class CancellationSignal(Protocol):
    def is_set(self) -> bool: ...
    def set(self) -> None: ...

VERSION = "1.2.0"
MODES = {"standard": (1, 2), "gruendlich": (2, 2), "streng": (4, 6)}
WARNING_CODES = {"unchanged_content_claim_normalized", "changed_content_without_change_note",
                 "protected_citation_suffix_restored"}
ERROR_CODES = {
    "invalid_input", "interrupted", "unresolved_material_findings", "unsafe_work_root",
    "model_or_validation_failed", "invalid_envelope", "wrong_round", "wrong_binding",
    "invalid_changes", "invalid_findings", "audit_mismatch", "invalid_release_envelope",
    "review_budget_exhausted", "review_startup_timeout", "invalid_protected_suffix",
}
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE_CHARS = 8 * 1024 * 1024
MAX_TEXT_CHARS = 2 * 1024 * 1024
SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
INSTRUCTIONS = (
    "Nutze pruefe_ergebnis, wenn die aktuelle Arbeitsanweisung einen zusätzlichen Prüflauf vorsieht. "
    "Übergib Auftrag, nötigen Kontext und optional den aktuellen Entwurf. "
    "Standard: eine Prüfrunde, eine zweite nur bei konkretem wesentlichem Befund. "
    "gruendlich: zwei Runden; streng: vier bis sechs nur auf ausdrücklichen Wunsch. "
    "Einfache Texte benötigen nach der geltenden Arbeitsanweisung keinen Controller. "
    "Nur status=released ist eine Controller-Freigabe. Bei withheld keine erfolgreiche "
    "technische Prüfung behaupten. Eine klar gekennzeichnete Antwort außerhalb des Controllers "
    "ist nur nach der übergeordneten Arbeitsanweisung und ohne bekannte kritische Inhaltsmängel zulässig. "
    "Kein automatischer Wiederholungsversuch nach Fehlern. "
    "Läuft über das vorhandene Codex-Konto und benötigt zusätzliche Codex-Nutzung. "
    "Dies sperrt nur die Ausgabe dieses Tools, "
    "nicht jede native Codex-Antwort. Keine Prüfung tatsächlicher Medien/Funktionen."
)

TOOLS = [
    {
        "name": "pruefe_ergebnis",
        "description": (
            "Prüft ein Textergebnis standardmäßig in einer Runde, bei konkretem "
            "wesentlichem Befund in zwei. gruendlich: zwei; streng: vier bis sechs "
            "nur auf ausdrücklichen Wunsch. Gibt nur die "
            "freigegebene Endfassung zurück; bei Fehlern oder offenen kritischen "
            "Problemen keine Fassung. Nutzt das vorhandene Codex-Konto: "
            "im Standard 1–2 zusätzliche Modellaufrufe mit Entwurf, 2–3 ohne Entwurf; "
            "verbraucht Codex-Kontingent und kann mehrere Minuten dauern. Code/Prompts "
            "werden als Text geprüft, keine Ausführung oder Mediengenerierung."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_CHARS,
                         "description": "Vollständiger Auftrag und verbindliche Vorgaben."},
                "context": {"type": "string", "maxLength": MAX_TEXT_CHARS,
                            "description": "Benötigte Belege, Präferenzen und bereits getroffene Entscheidungen."},
                "draft": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_CHARS,
                          "description": "Optional: vollständige erste Ergebnisfassung zur Prüfung."},
                "mode": {"type": "string", "enum": list(MODES), "default": "standard",
                         "description": "standard: 1–2; gruendlich: 2; streng: 4–6 nur ausdrücklich beauftragt."},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "status",
        "description": "Liest die lokale Funktion und Grenzen der Prüfschleife; kein Modellaufruf.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
]


class ProtocolError(Exception):
    def __init__(self, code: int, message: str):
        self.code, self.message = code, message


def local_status() -> dict[str, Any]:
    """Describe capabilities without starting a process or model."""
    modes = {name: {"min_rounds": bounds[0], "max_rounds": bounds[1],
                    "budget_seconds": POLICIES[name][2]} for name, bounds in MODES.items()}
    modes["standard"].update(startup_timeout_seconds=STANDARD_STARTUP_SECONDS,
                             cli_pilot_budget_seconds=STANDARD_PILOT_SECONDS)
    return {
        "status": "ready", "version": VERSION, "default_mode": "standard",
        "min_rounds": 1, "max_rounds": 2, "strict_available": True,
        "modes": modes,
        "gate_scope": "Nur Ergebnisse aus pruefe_ergebnis beziehungsweise cli.py.",
        "native_codex_output_gate": False,
        "real_media_or_execution_verified": False,
        "codex_login_checked": False,
        "model_call": False,
    }


def _safe_id(value: Any) -> str:
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else ""


def _safe_hash(value: Any) -> str | None:
    return value if isinstance(value, str) and SHA256.fullmatch(value) else None


def public_receipt(value: Any) -> dict[str, Any]:
    """Copy only the documented metadata; never forward arbitrary nested text."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("version", "rounds", "min_rounds", "max_rounds"):
        if type(value.get(key)) is int:
            out[key] = value[key]
    if type(value.get("budget_seconds")) is int and value["budget_seconds"] > 0:
        out["budget_seconds"] = value["budget_seconds"]
    if _safe_id(value.get("run_id")):
        out["run_id"] = value["run_id"]
    if value.get("status") in ("released", "withheld"):
        out["status"] = value["status"]
    if isinstance(value.get("mode"), str) and value["mode"] in MODES:
        out["mode"] = value["mode"]
    if isinstance(value.get("warnings"), list):
        out["warnings"] = [code for code in value["warnings"]
                           if isinstance(code, str) and code in WARNING_CODES]
    for key in ("task_sha256", "result_sha256"):
        if value.get(key) is None or _safe_hash(value.get(key)):
            out[key] = value.get(key)
    if type(value.get("limit_reached")) is bool:
        out["limit_reached"] = value["limit_reached"]
    findings = value.get("remaining_findings")
    if isinstance(findings, dict):
        out["remaining_findings"] = {
            key: number for key in ("critical", "major", "minor")
            if type(number := findings.get(key)) is int and number >= 0
        }
    if isinstance(value.get("chain"), list):
        chain = []
        for step in value["chain"][:6]:
            if not isinstance(step, dict):
                continue
            clean = {}
            if type(step.get("round")) is int:
                clean["round"] = step["round"]
            if _safe_id(step.get("request_id")):
                clean["request_id"] = step["request_id"]
            for key in ("input_sha256", "output_sha256", "request_sha256", "response_sha256"):
                if _safe_hash(step.get(key)):
                    clean[key] = step[key]
            chain.append(clean)
        out["chain"] = chain
    return out


def _valid_release(value: dict[str, Any], rounds: int, expected_mode: str | None,
                   expected_task_hash: str | None) -> bool:
    receipt = value.get("receipt")
    if not isinstance(receipt, dict):
        return False
    mode = receipt.get("mode")
    if not isinstance(mode, str) or mode not in MODES or (expected_mode is not None and mode != expected_mode):
        return False
    minimum, maximum = MODES[mode]
    if (type(receipt.get("version")) is not int or receipt["version"] != 2
            or type(receipt.get("rounds")) is not int or receipt["rounds"] != rounds
            or type(receipt.get("min_rounds")) is not int or receipt["min_rounds"] != minimum
            or type(receipt.get("max_rounds")) is not int or receipt["max_rounds"] != maximum
            or not minimum <= rounds <= maximum
            or receipt.get("status") != "released"
            or not _safe_id(value.get("run_id")) or receipt.get("run_id") != value["run_id"]
            or not _safe_hash(receipt.get("task_sha256"))
            or (expected_task_hash is not None and receipt["task_sha256"] != expected_task_hash)
            or not isinstance(value.get("content"), str) or not value["content"].strip()
            or receipt.get("result_sha256") != hashlib.sha256(value["content"].encode("utf-8")).hexdigest()):
        return False
    findings = receipt.get("remaining_findings")
    if (not isinstance(findings, dict)
            or any(type(findings.get(key)) is not int or findings[key] < 0
                   for key in ("critical", "major", "minor"))
            or findings["critical"] or findings["major"]):
        return False
    chain = receipt.get("chain")
    if not isinstance(chain, list) or len(chain) != rounds:
        return False
    previous = None
    for number, step in enumerate(chain, 1):
        if (not isinstance(step, dict) or type(step.get("round")) is not int
                or step["round"] != number or not _safe_id(step.get("request_id"))
                or any(not _safe_hash(step.get(key)) for key in (
                    "input_sha256", "output_sha256", "request_sha256", "response_sha256"))
                or (previous is not None and step["input_sha256"] != previous)):
            return False
        previous = step["output_sha256"]
    return previous == receipt["result_sha256"]


def public_result(value: Any, *, expected_mode: str | None = None,
                  expected_task_hash: str | None = None) -> dict[str, Any]:
    """Fail closed if the controller returns an invalid release envelope."""
    if not isinstance(value, dict):
        value = {}
    rounds = value.get("rounds", 0)
    if type(rounds) is not int or not 0 <= rounds <= 6:
        rounds = 0
    released = (value.get("status") == "released"
                and _valid_release(value, rounds, expected_mode, expected_task_hash))
    result = {"status": "released" if released else "withheld", "rounds": rounds,
              "run_id": _safe_id(value.get("run_id")),
              "receipt": public_receipt(value.get("receipt"))}
    if released:
        result["content"] = value["content"]
    else:
        code = value.get("error_code")
        result["error_code"] = code if isinstance(code, str) and code in ERROR_CODES else "invalid_release_envelope"
        # Exception details, model diagnostics and drafts must not escape here.
        result["reason"] = (
            "Keine Freigabe: Die vollständige Prüffolge und ihre Abschlussbedingungen "
            "wurden nicht erfolgreich erfüllt. Details stehen im privaten Laufprotokoll."
        )
    return result


def invoke_controller(task: str, context: str = "", draft: str | None = None,
                      mode: str = "standard",
                      progress: Callable[[str], None] | None = None,
                      controller: Callable[..., dict[str, Any]] | None = None,
                      cancel_event: CancellationSignal | None = None, pilot: bool = False) -> dict[str, Any]:
    """One shared output barrier for CLI and MCP. No intermediate stdout/stderr."""
    try:
        if not isinstance(mode, str) or mode not in MODES or type(pilot) is not bool or (pilot and mode != "standard"):
            return public_result({"error_code": "invalid_input"})
        if cancel_event is not None and cancel_event.is_set():
            return public_result({"error_code": "interrupted"})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if controller is None:
                from controller import run_controlled
                controller = run_controlled
            value = controller(task=task, context=context, draft=draft, mode=mode, progress=progress,
                               cancel_event=cancel_event, **({"pilot": True} if pilot else {}))
        if cancel_event is not None and cancel_event.is_set():
            value = dict(value) if isinstance(value, dict) else {}
            value["status"] = "withheld"
            value["error_code"] = "interrupted"
        return public_result(value, expected_mode=mode,
                             expected_task_hash=hashlib.sha256(task.encode("utf-8")).hexdigest())
    except Exception:
        return public_result({"error_code": "model_or_validation_failed"})


def _validate_arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict) or set(arguments) - {"task", "context", "draft", "mode"}:
        raise ProtocolError(-32602, "Ungültige Tool-Argumente.")
    if "task" not in arguments:
        raise ProtocolError(-32602, "task fehlt.")
    if "mode" in arguments and (not isinstance(arguments["mode"], str) or arguments["mode"] not in MODES):
        raise ProtocolError(-32602, "Unbekannter Prüfmodus.")
    for key, value in arguments.items():
        if not isinstance(value, str) or len(value) > MAX_TEXT_CHARS:
            raise ProtocolError(-32602, "Textargumente müssen begrenzte Zeichenketten sein.")
        if key in ("task", "draft") and not value.strip():
            raise ProtocolError(-32602, "task und draft dürfen nicht leer sein.")
    return arguments


class StdioServer:
    def __init__(self, output: TextIO, controller: Callable[..., dict[str, Any]] | None = None):
        self.output, self.controller = output, controller
        self.initialized = False
        self._output_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active: tuple[Any, CancellationSignal, threading.Thread] | None = None
        self._stopping = False

    def emit(self, message: dict[str, Any]) -> None:
        with self._output_lock:
            self.output.write(json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n")
            self.output.flush()

    @staticmethod
    def _tool_result(public: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(public, ensure_ascii=False)}],
                "structuredContent": public, "isError": public.get("status") == "withheld"}

    def cancel(self, request_id: Any) -> None:
        with self._state_lock:
            if self._active is not None and self._active[0] == request_id:
                self._active[1].set()

    def _review_worker(self, message: dict[str, Any], cancel_event: CancellationSignal) -> None:
        try:
            try:
                response = self.handle(message, cancel_event=cancel_event)
            except BaseException:
                response = {"jsonrpc": "2.0", "id": message.get("id"),
                            "result": self._tool_result(public_result({"error_code": "model_or_validation_failed"}))}
            # Serialize cancellation and publication: once cancellation has been
            # accepted, even a late controller release cannot cross the barrier.
            with self._state_lock:
                if cancel_event.is_set() or self._stopping:
                    response = {"jsonrpc": "2.0", "id": message.get("id"),
                                "result": self._tool_result(public_result({"error_code": "interrupted"}))}
                if response is not None:
                    self.emit(response)
        except (BrokenPipeError, OSError):
            cancel_event.set()
        finally:
            with self._state_lock:
                if self._active is not None and self._active[1] is cancel_event:
                    self._active = None

    def _start_review(self, message: dict[str, Any]) -> None:
        with self._state_lock:
            if self._stopping or self._active is not None:
                self.emit({"jsonrpc": "2.0", "id": message.get("id"), "error": {
                    "code": -32001,
                    "message": "Prüfschleife belegt. Erst den laufenden Auftrag abschließen oder abbrechen.",
                }})
                return
            cancel_event = CancellationToken()
            worker = threading.Thread(target=self._review_worker, args=(message, cancel_event),
                                      name="draft-review-loop-request", daemon=False)
            self._active = (message.get("id"), cancel_event, worker)
            worker.start()

    def _shutdown(self) -> None:
        with self._state_lock:
            self._stopping = True
            active = self._active
            if active is not None:
                active[1].set()
        # Controller/transport cancellation terminates its owned subprocess.
        # Wait for that cleanup instead of orphaning a model job on disconnect.
        if active is not None and active[2] is not threading.current_thread():
            active[2].join()

    def handle(self, message: Any, *, cancel_event: CancellationSignal | None = None) -> dict[str, Any] | None:
        request_id = message.get("id") if isinstance(message, dict) else None
        notification = isinstance(message, dict) and "id" not in message
        try:
            if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                    or not isinstance(message.get("method"), str)
                    or (not notification and type(request_id) not in (str, int))):
                raise ProtocolError(-32600, "Ungültige JSON-RPC-Anfrage.")
            method, params = message["method"], message.get("params", {})
            if not isinstance(params, dict):
                raise ProtocolError(-32602, "params muss ein Objekt sein.")
            # Notifications must never start a model run and never receive a reply.
            if notification:
                if method == "notifications/cancelled" and type(params.get("requestId")) in (str, int):
                    self.cancel(params["requestId"])
                return None
            if method == "initialize":
                client = params.get("clientInfo")
                if (self.initialized or not isinstance(params.get("protocolVersion"), str)
                        or not isinstance(params.get("capabilities"), dict)
                        or not isinstance(client, dict)
                        or not isinstance(client.get("name"), str)
                        or not isinstance(client.get("version"), str)):
                    raise ProtocolError(-32602, "Ungültige oder wiederholte Initialisierung.")
                version = params["protocolVersion"]
                if version not in SUPPORTED_PROTOCOLS:
                    version = SUPPORTED_PROTOCOLS[0]
                self.initialized = True
                result = {"protocolVersion": version, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "draft-review-loop", "version": VERSION},
                          "instructions": INSTRUCTIONS}
            elif method == "ping":
                if params:
                    raise ProtocolError(-32602, "ping erwartet keine Parameter.")
                result = {}
            elif method in ("tools/list", "tools/call"):
                if not self.initialized:
                    raise ProtocolError(-32002, "Server zuerst initialisieren.")
                if method == "tools/list":
                    if set(params) - {"cursor", "_meta"} or params.get("cursor"):
                        raise ProtocolError(-32602, "Ungültige Listenparameter.")
                    result = {"tools": TOOLS}
                else:
                    if set(params) - {"name", "arguments", "_meta"}:
                        raise ProtocolError(-32602, "Ungültige Tool-Parameter.")
                    name, arguments = params.get("name"), params.get("arguments", {})
                    if name == "status":
                        if arguments != {}:
                            raise ProtocolError(-32602, "status erwartet keine Argumente.")
                        public = local_status()
                    elif name == "pruefe_ergebnis":
                        arguments = _validate_arguments(arguments)
                        meta = params.get("_meta", {})
                        if not isinstance(meta, dict):
                            raise ProtocolError(-32602, "_meta muss ein Objekt sein.")
                        token = meta.get("progressToken")
                        if token is not None and type(token) not in (str, int):
                            raise ProtocolError(-32602, "Ungültiger Fortschrittstoken.")
                        counter = 0

                        def progress(_phase: str) -> None:
                            nonlocal counter
                            if token is not None and not (cancel_event is not None and cancel_event.is_set()):
                                counter += 1
                                self.emit({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                                    "progressToken": token, "progress": counter,
                                    "message": "Prüfschleife läuft; Ergebnis bleibt bis zur Freigabe gesperrt.",
                                }})

                        public = invoke_controller(**arguments, progress=progress, controller=self.controller,
                                                   cancel_event=cancel_event)
                    else:
                        raise ProtocolError(-32602, "Unbekanntes Tool.")
                    result = self._tool_result(public)
            else:
                raise ProtocolError(-32601, "Unbekannte Methode.")
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ProtocolError as error:
            if notification:
                return None
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": error.code, "message": error.message}}
        except Exception:
            if notification:
                return None
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32603, "message": "Interner Fehler; kein Ergebnis freigegeben."}}

    def serve(self, source: TextIO) -> None:
        try:
            while True:
                line = source.readline(MAX_LINE_CHARS + 1)
                if not line:
                    return
                if len(line) > MAX_LINE_CHARS:
                    while line and not line.endswith("\n"):
                        line = source.readline(MAX_LINE_CHARS + 1)
                    self.emit({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32600, "message": "Anfrage zu groß."}})
                    continue
                try:
                    message = json.loads(line, parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()))
                except (ValueError, RecursionError):
                    self.emit({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "Ungültiges JSON."}})
                    continue
                params = message.get("params") if isinstance(message, dict) else None
                if (isinstance(message, dict) and "id" in message and message.get("method") == "tools/call"
                        and isinstance(params, dict) and params.get("name") == "pruefe_ergebnis"):
                    self._start_review(message)
                else:
                    response = self.handle(message)
                    if response is not None:
                        self.emit(response)
        finally:
            self._shutdown()


def main() -> int:
    try:
        StdioServer(sys.stdout).serve(sys.stdin)
    except (BrokenPipeError, KeyboardInterrupt):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
