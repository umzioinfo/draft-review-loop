# Draft Review Loop – die Prüfschleife für Textentwürfe

Das Programm vergleicht einen Text mit deinem Auftrag und den mitgelieferten Belegen. Dazu ruft es Codex auf. Meldet die letzte Prüfung noch schwere Fehler oder fehlt eine gültige Antwort, hält das Programm den Text zurück. So kann zum Beispiel ein Skript die Veröffentlichung einer fehlerhaften Versionsmeldung stoppen.

[English guide](README.md) · [Beispieldaten](examples) · [Tests](tests)

## Was die Prüfung an einem Beispiel bewirkt

Im [Entwurf](examples/draft.txt) steht, dass Bilder bis 50 MB erlaubt sind, TIFF unterstützt wird und der Upload doppelt so schnell ist. Die [Vorgaben](examples/context.txt) belegen nur PNG und JPEG bis 20 MB pro Datei. In einem echten Test mit Codex blieb folgender Satz übrig:

> You can upload PNG and JPEG files up to 20 MB per file.

Die KI kann Fehler übersehen. Sie beurteilt den Text anhand der übergebenen Informationen. Technische Tests und die Prüfung von Quellen, Bildern oder Ton bleiben eigene Aufgaben.

## Ohne Konto ausprobieren

Öffne den Projektordner im Terminal. Du brauchst Python ab Version 3.9 und ein System mit den Dateirechten und Prozessfunktionen von macOS oder Linux. Die folgenden drei Befehle laufen ohne zusätzliche Python-Pakete und ohne Modellaufruf.

```sh
python3 demo.py
python3 cli.py --status
python3 -m unittest discover -s tests
```

Die Demo spielt zwei vorgegebene Antworten durch die echte Prüflogik. Einmal gibt sie den korrigierten Text aus. Beim zweiten Versuch meldet der Prüfer einen fehlenden Beleg und das Programm hält den Text zurück. Die Demo arbeitet in einem temporären Ordner. Der Status zeigt die verfügbaren Funktionen. Die Anmeldung prüft er dabei nicht.

Der [Benchmark-Pilot (Englisch)](benchmarks/README.md) enthält drei synthetische Fälle und feste Bewertungskriterien. `python3 benchmark.py` prüft die tatsächliche CLI mit vorgegebenen Antworten, ohne Modellaufrufe. Das ist kein Nachweis der Modellqualität.

## Einen Text mit Codex prüfen

Installiere die [Codex CLI](https://developers.openai.com/codex/cli/) und melde dich mit ChatGPT an. Der Befehl `codex` muss auffindbar sein. Auf dem Mac sucht das Programm zusätzlich in der ChatGPT-App. Bei einer echten Prüfung geht der eingegebene Text an OpenAI. Die Aufrufe verbrauchen Codex-Kontingent.

```sh
python3 cli.py --task-file examples/task.txt \
  --context-file examples/context.txt \
  --draft-file examples/draft.txt --show-receipt
```

Ersetze die drei Beispieldateien durch eigene UTF-8-Textdateien. In `task.txt` steht der Auftrag, in `context.txt` stehen die Belege und in `draft.txt` steht der Entwurf. Die Zielsprache kannst du im Auftrag wählen. Ohne Entwurf kommt ein Aufruf für die erste Fassung hinzu.

| Modus | Zusätzliche Prüfungen | Zeitbudget insgesamt |
| --- | ---: | ---: |
| `standard` | 1, bei wesentlichem Korrekturbedarf bis zu 2 | 360 Sekunden |
| `gruendlich` | 2 | 180 Sekunden |
| `streng` | 4 bis 6 | 600 Sekunden |

Die Option `--pilot` begrenzt den Standardlauf auf 60 Sekunden. Im Standardmodus hat jeder Aufruf 25 Sekunden Zeit, den Start zu bestätigen.

## Ergebnis verwenden

Bei Erfolg gibt das Programm den geprüften Text aus und endet mit dem Wert `0`. Bei einem Fehler oder einer verweigerten Freigabe endet es mit `2`. Die normale Textausgabe bleibt dann leer. Ein abgefangener Abbruch über die Tastatur kann den Wert `130` liefern.

Fortschritt und der optionale Prüfbeleg erscheinen im getrennten Diagnosekanal. Vor der Freigabe prüft das Programm mit digitalen Prüfsummen, ob die gespeicherten Fassungen zusammenpassen. Das betrifft nur Text, den du durch dieses Werkzeug prüfst.

### Geprüfte Fassung lokal an ein anderes Programm übergeben

Eine direkte Umleitung mit `> accepted.txt` leert die bisherige Datei bereits vor der Prüfung, auch wenn sie später scheitert. Das [Dateiübergabe-Beispiel](examples/review_to_file.py) ersetzt die Datei erst, wenn die tatsächliche CLI erfolgreich endet und einen nicht leeren Text liefert. Teste diese Übergabe ohne Codex-Konto und Modellaufrufe. Führe in einer ausgecheckten Projektfassung, die das Beispiel enthält, folgenden Befehl aus:

```sh
python3 -m unittest discover -s tests -p 'test_review_to_file.py' -v
```

Die neun Tests verwenden temporäre Dateien und vorgegebene Prüfantworten. Sie zeigen unter anderem, dass eine erfolgreich geprüfte Fassung die alte ersetzt und eine verweigerte Freigabe die alte Fassung unverändert lässt. Sie messen nicht die Modellqualität.

Erstelle für eine echte Prüfung im Projektordner einen privaten Ordner mit `mkdir -m 700 private`. Falls er bereits existiert, prüfe zuerst, ob er dir gehört, kein symbolischer Link ist und ausschließlich dir Zugriff gewährt (Dateirechte 700). Verwende keinen gemeinsam genutzten Ordner. Führe anschließend aus:

```sh
python3 examples/review_to_file.py --task-file examples/task.txt \
  --context-file examples/context.txt --draft-file examples/draft.txt \
  --output private/accepted.txt
```

Dieses Beispiel führt eine **echte Codex-Prüfung** aus, mit demselben Datenversand und Kontingentverbrauch wie oben. Bei verweigerter Freigabe oder Prüffehler bleibt eine vorhandene Fassung unverändert. Falls vorher keine Datei existierte, wird keine angelegt. Prüfe immer den aktuellen Rückgabewert vor der Weiterverarbeitung: Eine ältere freigegebene Fassung kann veraltet sein. Verwende einen privaten lokalen Ordner mit nur einem schreibenden Programm, halte die Ausgabe aus Git heraus und verwende keine Eingabedatei als Ziel. Dies ist eine lokale Übergabe, keine Veröffentlichung oder Garantie gegen Systemabstürze.

## In Codex einbinden

Über die Werkzeugschnittstelle MCP kann Codex die Prüfung direkt aufrufen. Trage dazu in der Datei `config.toml` von Codex den folgenden Abschnitt mit dem tatsächlichen vollständigen Dateipfad ein. [Anleitung von OpenAI](https://learn.chatgpt.com/docs/extend/mcp)

```toml
[mcp_servers.draft_review_loop]
command = "python3"
args = ["/absoluter/pfad/zu/draft-review-loop/mcp_server.py"]
tool_timeout_sec = 660
```

Verbinde das Werkzeug neu und rufe zuerst `status` auf. `ready` bedeutet nur, dass der lokale MCP-Server antwortet; Codex-Anmeldung und Modell werden dabei nicht geprüft. Echte Prüfungen laufen über OpenAI, nicht über ein lokales Modell. Für `pruefe_ergebnis` ist der Auftrag `task` erforderlich. Optional sind `context`, `draft` und `mode`. Das Werkzeug bearbeitet pro Prozess einen Auftrag gleichzeitig. Bei `withheld` erhältst du einen Fehlercode. Bei `released` erhältst du die geprüfte Fassung.

## Daten und Voraussetzungen

- Übergebe nur Angaben, die du zur Prüfung an OpenAI senden möchtest. Das Programm hängt deine persönliche Datei `AGENTS.md` nicht an den Auftrag an.
- Echte Prüfläufe speichern Eingaben, Zwischenfassungen und Protokolle unverschlüsselt unter `~/.draft-review-loop/runs/`. Die Ordner sind für den jeweiligen Benutzer zugänglich. Du kannst abgeschlossene Läufe nach Bedarf löschen. Halte diese Daten aus GitHub und Fehlerberichten heraus.
- Echte Prüfungen verwenden den ChatGPT-Zugang und ein unterstütztes OpenAI-Modell. Das Programm liest die Modellauswahl aus dem Hauptteil der Codex-Konfiguration. Andere Anbieter und eine profilabhängige Modellwahl werden abgelehnt.
- Der echte Probelauf lief unter macOS mit Python 3.9.6 und Codex CLI 0.177.1. Andere CLI-Versionen können abweichende Optionen oder Antwortformate haben.

## Mithelfen

Wenn die Prüfung einen Widerspruch übersieht, beschreibe den Fehler anhand eines kurzen anonymisierten Beispiels. Gib das erwartete Ergebnis, die verwendeten Versionen und gegebenenfalls den Fehlercode an. Prüfe Änderungen mit der Testsammlung, bevor du sie einreichst.

Eigenständiges Projekt der Community. [MIT-Lizenz](LICENSE).
