"""A bounded controller. Only it, never a model response, decides release.

The gate proves the sequence of validated calls, not truth or reasoning quality.
Intermediates remain in a private run directory; public receipts contain metadata.
"""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import threading
import time
import uuid
from codex_transport import TransportStartupTimeout


MIN_ROUNDS = 1
MAX_ROUNDS = 2
STANDARD_STARTUP_SECONDS = 25
STANDARD_PILOT_SECONDS = 60
POLICIES = {'standard': (1, 2, 360, 'medium'), 'gruendlich': (2, 2, 180, 'high'),
            'streng': (4, 6, 600, None)}
MAX_TASK = 64000
MAX_CONTEXT = 256000
MAX_CONTENT = 512000
FOCI = (
    "Zieltreue, ausdrückliche Vorgaben, tragende Annahmen und Tatsachenbehauptungen",
    "Denkfehler, Widersprüche, stärkster begründeter Einwand und Gegenbeispiele",
    "Grundgedanken und tatsächlichen Nutzen verbessern; ernsthafte Alternative berücksichtigen",
    "Gesamt- und Rückprüfung gegen Originalauftrag, konkrete Anwendung, geschützte Stärken",
    "Verbleibende konkrete Schwächen beheben; aktuelle Gesamtfassung erneut gegenprüfen",
    "Letzte Gesamt- und Rückprüfung; offene wesentliche Mängel ausdrücklich als ungelöst melden",
)
FIELDS = {"request_id", "input_sha256", "round", "content", "findings", "changes", "needs_more", "blocked", "summary"}
CITATION = re.compile(r'<oai-mem-citation>.*?</oai-mem-citation>', re.DOTALL)


def _focus(mode, number):
    if mode == 'streng':
        return FOCI[number - 1]
    return ("Prüfe Zieltreue, Belege, Denkfehler und stärkstes Gegenargument; verbessere den "
            "Grundgedanken bei erkennbarem Nutzen. Prüfe die vollständige Endfassung erneut "
            "gegen Auftrag, Original und geschützte Stärken. Behebe relevante Mängel direkt. "
            "Keine weitere Runde für bloße Stilalternativen oder eine unverändert gute Fassung."
            if number == 1 else
            "Behebe die konkret verbliebenen wesentlichen Mängel und prüfe die Gesamtfassung. "
            "Melde kritische fehlende Voraussetzungen ehrlich; erfinde keine neue Perfektionsrunde.")


class GateError(Exception):
    pass


class CancellationToken:
    """Cancellation and the final atomic commit have one ordering point."""
    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()

    def is_set(self):
        return self._event.is_set()

    def set(self):
        with self._lock:
            self._event.set()

    def commit(self, action):
        with self._lock:
            if self._event.is_set():
                raise KeyboardInterrupt()
            return action()


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def object_digest(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def _text(value, limit, allow_empty=False):
    if not isinstance(value, str) or len(value.encode("utf-8")) > limit:
        raise GateError("invalid_input")
    if not allow_empty and not value.strip():
        raise GateError("invalid_input")
    return value


def _write(path, data, commit=None):
    # All files are new, in an exclusively created private directory.
    blob = data.encode("utf-8") if isinstance(data, str) else data
    pending = path.parent / (".pending-" + str(uuid.uuid4()))
    fd = os.open(str(pending), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        action = lambda: os.link(str(pending), str(path))
        if commit:
            commit(action)
        else:
            action()  # atomic, refuses existing destinations
    finally:
        try:
            pending.unlink(missing_ok=True)
        except OSError:
            pass  # Cleanup cannot reverse an already committed decision.


def _json(path, value, commit=None):
    _write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n", commit=commit)


def _validate(answer, request):
    if not isinstance(answer, dict) or set(answer) != FIELDS:
        raise GateError("invalid_envelope")
    if type(answer["round"]) is not int or answer["round"] != request["round"]:
        raise GateError("wrong_round")
    for field in ("request_id", "input_sha256"):
        if answer[field] != request[field]:
            raise GateError("wrong_binding")
    for field in ("needs_more", "blocked"):
        if type(answer[field]) is not bool:
            raise GateError("invalid_envelope")
    _text(answer["content"], MAX_CONTENT)
    _text(answer["summary"], 16000)
    if not isinstance(answer["changes"], list) or len(answer["changes"]) > 100:
        raise GateError("invalid_changes")
    for change in answer["changes"]:
        _text(change, 16000)
    if not isinstance(answer["findings"], list) or len(answer["findings"]) > 100:
        raise GateError("invalid_findings")
    for finding in answer["findings"]:
        if not isinstance(finding, dict) or set(finding) != {"severity", "issue", "action"}:
            raise GateError("invalid_findings")
        if finding["severity"] not in ("critical", "major", "minor"):
            raise GateError("invalid_findings")
        _text(finding["issue"], 16000)
        _text(finding["action"], 16000)


def _normalize(answer, request, suffix, warnings):
    """Correct descriptive metadata without a new model call or invented edits."""
    answer = json.loads(json.dumps(answer, ensure_ascii=False))
    if suffix:
        content = answer['content']
        for tag in ('<oai-mem-citation', '</oai-mem-citation'):
            if content.count(tag) != content.count(tag + '>'):
                raise GateError('invalid_protected_suffix')
        inside = False
        for tag in re.findall(r'</?oai-mem-citation>', content):
            opening = tag == '<oai-mem-citation>'
            if opening == inside:
                raise GateError('invalid_protected_suffix')
            inside = opening
        if inside:
            raise GateError('invalid_protected_suffix')
        matches = list(CITATION.finditer(answer['content']))
        body = CITATION.sub('', content).rstrip()
        if not body.strip():
            raise GateError('invalid_protected_suffix')
        correct = (len(matches) == 1 and matches[0].group() == suffix
                   and not answer['content'][matches[0].end():].strip())
        if not correct:
            answer['content'] = body + '\n\n' + suffix
            warnings.append('protected_citation_suffix_restored')
    if request['stage'] == 'review':
        changed = answer['content'] != request['current']
        if not changed and answer['changes']:
            answer['changes'] = []
            warnings.append('unchanged_content_claim_normalized')
        elif changed and not answer['changes']:
            # The actual diff is recorded by hashes; do not invent a narrative.
            warnings.append('changed_content_without_change_note')
    return answer


def _counts(answer):
    counts = {"critical": 0, "major": 0, "minor": 0}
    if answer:
        for finding in answer["findings"]:
            counts[finding["severity"]] += 1
    return counts


def _needs_more(answer, mode='streng'):
    counts = _counts(answer)
    material = answer["blocked"] or counts["critical"] > 0 or counts["major"] > 0
    if mode == 'standard':
        # A second text review cannot supply missing external evidence. The
        # reviewer must request a useful repair; this never relaxes release.
        return material and answer['needs_more']
    return material or (mode == 'streng' and answer['needs_more'])


def _verify_chain(run_dir, chain, original, task_hash, context, expected_final, mode, minimum, maximum):
    """Read persisted inputs/outputs back before release; never trust only a count."""
    current = original
    seen = set()
    for number, entry in enumerate(chain, 1):
        if entry["round"] != number or entry["request_id"] in seen:
            raise GateError("audit_mismatch")
        seen.add(entry["request_id"])
        stage_dir = run_dir / ("round-%02d" % number)
        request = json.loads((stage_dir / "request.json").read_text(encoding="utf-8"))
        answer = json.loads((stage_dir / "validated.json").read_text(encoding="utf-8"))
        _validate(answer, request)
        if (request["stage"] != "review" or request["round"] != number
                or request["focus"] != _focus(mode, number) or request["context"] != context
                or request["current"] != current or request["original"] != original
                or digest(request["task"]) != task_hash
                or request["input_sha256"] != digest(current)
                or entry["request_id"] != request["request_id"]
                or entry["input_sha256"] != digest(current)
                or entry["output_sha256"] != digest(answer["content"])
                or entry["request_sha256"] != object_digest(request)
                or entry["response_sha256"] != object_digest(answer)):
            raise GateError("audit_mismatch")
        current = answer["content"]
    if current != expected_final or not minimum <= len(chain) <= maximum:
        raise GateError("audit_mismatch")
    # The persisted final judgement is part of the release decision too.
    counts = _counts(answer)
    if answer["blocked"] or counts["critical"] or counts["major"]:
        raise GateError("audit_mismatch")


def run_controlled(task, context="", draft=None, work_root=None, runner=None, progress=None, cancel_event=None, mode='standard', pilot=False):
    """Return only a released final content, or a content-free withheld result.

    A runner is the external-model boundary. Tests replace that boundary, not the
    controller. Standard is one holistic review, at most one material repair.
    Four-to-six rounds remain available only through explicit strict mode.
    """
    cancel_event = cancel_event if cancel_event is not None else CancellationToken()
    run_id = str(uuid.uuid4())
    run_dir = None
    chain = []
    last = None
    task_hash = ""
    failure = "invalid_input"
    minimum, maximum, budget, effort = POLICIES['standard']
    deadline = time.monotonic() + budget
    warnings = []
    suffix = ''

    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()

    def check_budget():
        if time.monotonic() >= deadline:
            raise GateError('review_budget_exhausted')

    def commit_release(action):
        check_budget()
        commit = getattr(cancel_event, "commit", None)
        if commit is not None:
            return commit(action)
        # Compatible with ordinary Event callers; MCP/CLI use the coordinated token.
        check_cancelled()
        return action()

    def notify(message):
        if progress:
            try:
                progress(message)
            except Exception:
                pass  # A broken progress display must not change the gate.

    def receipt(status):
        return {
            "version": 2, "run_id": run_id, "task_sha256": task_hash,
            "status": status, "rounds": len(chain), "mode": mode,
            "min_rounds": minimum, "max_rounds": maximum, "chain": chain,
            "warnings": sorted(set(warnings)), "budget_seconds": budget,
            "result_sha256": digest(last["content"]) if last else None,
            "remaining_findings": _counts(last),
            "limit_reached": len(chain) == maximum and bool(last and _needs_more(last, mode)),
        }

    try:
        if not isinstance(mode, str) or mode not in POLICIES:
            raise GateError('invalid_input')
        minimum, maximum, budget, effort = POLICIES[mode]
        if type(pilot) is not bool or (pilot and mode != 'standard'):
            raise GateError('invalid_input')
        if pilot:
            budget = STANDARD_PILOT_SECONDS
        deadline = time.monotonic() + budget
        check_cancelled()
        _text(task, MAX_TASK)
        _text(context, MAX_CONTEXT, allow_empty=True)
        if draft is not None:
            _text(draft, MAX_CONTENT)
        task_hash = digest(task)
        root = Path(work_root) if work_root is not None else Path.home() / ".draft-review-loop" / "runs"
        if root.is_symlink():
            raise GateError("unsafe_work_root")
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not root.is_dir() or root.stat().st_uid != os.getuid():
            raise GateError("unsafe_work_root")
        os.chmod(str(root), 0o700)
        run_dir = root / run_id
        run_dir.mkdir(mode=0o700)
        _json(run_dir / "input.json", {"task": task, "context": context, "provided_draft": draft})
        failure = "model_or_validation_failed"
        if runner is None:
            from codex_transport import CodexTransport
            transport_options = {"cancel_event": cancel_event, "reasoning_effort": effort}
            if mode == "standard":
                transport_options["timeout"] = budget
                transport_options["startup_timeout"] = STANDARD_STARTUP_SECONDS
            runner = CodexTransport(**transport_options)

        def call(stage, number, current, original, focus):
            check_cancelled()
            check_budget()
            stage_dir = run_dir / ("draft" if stage == "draft" else "round-%02d" % number)
            stage_dir.mkdir(mode=0o700)
            request = {
                "stage": stage, "round": number, "request_id": str(uuid.uuid4()),
                "input_sha256": digest(current), "task": task, "context": context,
                "current": current, "original": original, "focus": focus,
            }
            _json(stage_dir / "request.json", request)
            if hasattr(runner, 'timeout'):
                runner.timeout = min(runner.timeout, max(0.01, deadline - time.monotonic()))
            answer = runner(request, stage_dir)
            check_cancelled()
            check_budget()
            _validate(answer, request)
            answer = _normalize(answer, request, suffix, warnings)
            _json(stage_dir / "validated.json", answer)
            return request, answer

        if draft is None:
            notify("Erster Entwurf wird erstellt; Ausgabe bleibt gesperrt.")
            _, first = call("draft", 0, "", "", "Vollständigen ersten Entwurf erstellen")
            draft = first["content"]
        original = draft
        current = draft
        citations = list(CITATION.finditer(original))
        if len(citations) == 1 and not original[citations[0].end():].strip():
            suffix = citations[0].group()
        _write(run_dir / "original.md", original)
        for number in range(1, maximum + 1):
            notify("Prüfrunde %d von höchstens %d; Ausgabe bleibt gesperrt." % (number, maximum))
            request, answer = call("review", number, current, original, _focus(mode, number))
            entry = {"round": number, "request_id": request["request_id"],
                     "input_sha256": request["input_sha256"], "output_sha256": digest(answer["content"]),
                     "request_sha256": object_digest(request), "response_sha256": object_digest(answer)}
            chain.append(entry)
            current = answer["content"]
            last = answer
            if number >= minimum and not _needs_more(answer, mode):
                break
        counts = _counts(last)
        if last["blocked"] or counts["critical"] or counts["major"]:
            failure = "unresolved_material_findings"
            raise GateError(failure)
        _verify_chain(run_dir, chain, original, task_hash, context, current, mode, minimum, maximum)
        check_cancelled()
        public_receipt = receipt("released")
        # One atomic artifact is the authoritative commit: content and receipt
        # cannot disagree because of a failure between two separate writes.
        _json(run_dir / "freigabe.json", {"receipt": public_receipt, "content": current}, commit=commit_release)
        try:
            _json(run_dir / "receipt.json", public_receipt)
        except OSError:
            pass  # Optional metadata copy; freigabe.json is authoritative.
        notify("Ergebnis nach %d Prüfrunden freigegeben." % len(chain))
        return {"status": "released", "content": current, "rounds": len(chain),
                "run_id": run_id, "receipt": public_receipt,
                "reason": "Die für den gewählten Modus nötige Prüfung ist abgeschlossen."}
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, KeyboardInterrupt):
            failure = "interrupted"
        elif isinstance(error, GateError):
            failure = str(error)
        elif isinstance(error, TransportStartupTimeout):
            failure = "review_startup_timeout"
        elif time.monotonic() >= deadline:
            # The transport also receives the remaining total budget. A
            # timeout at that deadline is not an unexplained model failure.
            failure = "review_budget_exhausted"
        public_receipt = receipt("withheld")
        if run_dir is not None:
            try:
                if not (run_dir / "receipt.json").exists():
                    _json(run_dir / "receipt.json", public_receipt)
                _json(run_dir / "failure.json", {"code": failure, "exception_type": type(error).__name__})
            except Exception:
                pass
        reasons = {
            "invalid_input": "Ungültige oder zu umfangreiche Eingabe; keine Freigabe.",
            "interrupted": "Prüfung abgebrochen; keine Freigabe.",
            "unresolved_material_findings": "Wesentliche offene Mängel bestehen weiterhin; keine Freigabe.",
            "review_budget_exhausted": "Zeitbudget der Zusatzprüfung erreicht; kein automatischer Neustart.",
            "review_startup_timeout": "Codex hat seine Prüfstufe innerhalb der Startfrist nicht bestätigt.",
        }
        return {"status": "withheld", "rounds": len(chain), "run_id": run_id,
                "receipt": public_receipt, "error_code": failure,
                "reason": reasons.get(failure, "Modellaufruf, Datenprüfung oder Speicherung fehlgeschlagen; keine Freigabe.")}
