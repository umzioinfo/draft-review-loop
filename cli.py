#!/usr/bin/env python3
"""Command-line entrypoint. stdout remains empty until a result is released."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from mcp_server import MAX_TEXT_CHARS, MODES, invoke_controller, local_status
from controller import CancellationToken


def _read_file(path: str) -> str:
    with Path(path).open("r", encoding="utf-8") as source:
        text = source.read(MAX_TEXT_CHARS + 1)
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("Eingabedatei zu groß.")
    return text


def main(argv: list[str] | None = None, *, stdin: TextIO | None = None,
         stdout: TextIO | None = None, stderr: TextIO | None = None,
         controller: Callable[..., dict[str, Any]] | None = None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    parser = argparse.ArgumentParser(description=(
        "Standard: eine bis zwei Prüfrunden; gruendlich: zwei; streng: vier bis sechs. "
        "Nur die freigegebene Endfassung "
        "wird auf stdout ausgegeben. Nutzt zusätzliches Codex-Kontingent."))
    task_input = parser.add_mutually_exclusive_group()
    task_input.add_argument("--task", help="Vollständiger Auftrag als Text; sonst Eingabe von stdin.")
    task_input.add_argument("--task-file", help="UTF-8-Datei mit dem vollständigen Auftrag.")
    parser.add_argument("--context-file", help="UTF-8-Datei mit benötigtem Kontext und Belegen.")
    parser.add_argument("--draft-file", help="UTF-8-Datei mit bereits vollständigem Erstentwurf.")
    parser.add_argument("--mode", choices=tuple(MODES), default="standard",
                        help="standard: 1–2; gruendlich: 2; streng: 4–6 nur ausdrücklich beauftragt.")
    parser.add_argument("--status", action="store_true", help="Nur lokale Funktion anzeigen; kein Modellaufruf.")
    parser.add_argument("--pilot", action="store_true", help="Standardprüfung mit höchstens 60 Sekunden Gesamtbudget.")
    parser.add_argument("--show-receipt", action="store_true", help="Metadatenbeleg zusätzlich auf stderr ausgeben.")
    args = parser.parse_args(argv)
    if args.pilot and (args.status or args.mode != "standard"):
        print("--pilot erfordert eine Standardprüfung.", file=stderr)
        return 2
    if args.status:
        if any((args.task is not None, args.task_file, args.context_file, args.draft_file)):
            print("--status kann nicht mit Auftragsdaten kombiniert werden.", file=stderr)
            return 2
        print(json.dumps(local_status(), ensure_ascii=False, indent=2), file=stdout)
        return 0
    try:
        task = args.task if args.task is not None else (
            _read_file(args.task_file) if args.task_file else stdin.read(MAX_TEXT_CHARS + 1))
        context = _read_file(args.context_file) if args.context_file else ""
        draft = _read_file(args.draft_file) if args.draft_file else None
        if not task.strip() or len(task) > MAX_TEXT_CHARS or (draft is not None and not draft.strip()):
            raise ValueError("Auftrag und vorhandener Entwurf dürfen nicht leer oder zu groß sein.")
    except (OSError, UnicodeError, ValueError):
        print("Eingabe ungültig oder UTF-8-Datei nicht lesbar. Kein Ergebnis freigegeben.", file=stderr)
        return 2

    def progress(_phase: str) -> None:
        print("Prüfschleife läuft; Ergebnis bleibt bis zur Freigabe gesperrt.", file=stderr, flush=True)

    cancel_event = CancellationToken()
    try:
        result = invoke_controller(task=task, context=context, draft=draft, mode=args.mode,
                                   progress=progress, controller=controller, cancel_event=cancel_event, pilot=args.pilot)
    except KeyboardInterrupt:
        cancel_event.set()
        print("Abgebrochen. Kein Ergebnis freigegeben.", file=stderr)
        return 130
    if args.show_receipt:
        print(json.dumps(result["receipt"], ensure_ascii=False), file=stderr)
    if result["status"] != "released":
        print(f"{result['reason']} Fehlercode: {result['error_code']}", file=stderr)
        return 2
    print(result["content"], file=stdout)
    round_label = "Prüfrunde" if result["rounds"] == 1 else "Prüfrunden"
    print(f"Freigegeben nach {result['rounds']} {round_label}. Lauf: {result['run_id']}", file=stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
