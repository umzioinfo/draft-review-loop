# Paired review pilot (synthetic, version 1)

**Purpose:** measure whether review removes unsupported claims, preserves correct facts, and withholds an unpublishable answer. The three frozen cases in [cases.json](cases.json) are fictional; no private data is required. This is a small pilot, not a general model benchmark.

## Reproduce the offline gate check

From the repository root, with Python 3.9+:

```sh
python3 benchmark.py
```

A is the supplied draft; B is the actual CLI output when the real controller receives a **scripted** response. The script checks exact output, exit code, and one scripted call per case. The missing-date case must exit 2 with no stdout and the expected material-finding error. Runs stay in a temporary directory, removed after each case. No Codex commands, credentials, or network calls are used.

| Case | Expected B | What the fixture exercises |
| --- | --- | --- |
| release-unsupported | release corrected sentence | intentionally remove three unsupported claims and preserve three supported facts |
| release-already-correct | release identical sentence | no unnecessary change or false blocking |
| docs-missing-rollout-date | withhold, empty stdout | no invented date and no incomplete announcement released |

The reported elapsed time is local scripted harness time only. Passing shows that the CLI/controller handled stipulated responses. It **does not** show that any real model detects these errors, that review improves factual accuracy, or that a receipt guarantees truth.

## Run a later live comparison (optional; uses model allowance)

Do not run live calls in CI. Use only these synthetic inputs. Leave the fixed scoring sheet and expected status out of the model inputs. Record commit, fixture version, CLI/model version, mode and reasoning settings, date, and any failures before scoring. Do not retry selectively or omit failures.

1. For each case, compare A0 (supplied draft, no extra call) to B (standard Draft Review Loop with the same task, evidence and draft). Freeze the input files before running. For a stronger baseline, also run A1: a **single direct revision call** using exactly the same task, evidence, draft, same model and reasoning settings, with an explicit instruction to abstain if a required fact is missing. A0 measures change from an existing draft; A1 tests whether the loop improves on ordinary single-pass revision. Do not claim the latter comparison if A1 was not run.
2. To create only the three input files for each case, in a fresh temporary directory outside the repository:

   ```sh
   python3 - <<'PY'
   import json
   import tempfile
   from pathlib import Path
   root = Path(tempfile.mkdtemp(prefix="review-pilot-"))
   for case in json.loads(Path("benchmarks/cases.json").read_text(encoding="utf-8"))["cases"]:
       folder = root / case["id"]
       folder.mkdir()
       for key in ("task", "context", "draft"):
           (folder / (key + ".txt")).write_text(case[key], encoding="utf-8")
   print(root)
   PY
   ```

   If you explicitly elect to spend model allowance, substitute the printed path for ROOT and a case ID for CASE. Run once per case:

   ```sh
   python3 cli.py --task-file ROOT/CASE/task.txt \
     --context-file ROOT/CASE/context.txt --draft-file ROOT/CASE/draft.txt \
     --mode standard --show-receipt > ROOT/CASE/review.txt 2> ROOT/CASE/diagnostics.txt
   ```

   Immediately record the exit code and wall-clock duration. For B, count review calls from validated receipt rounds on success; on failed or interrupted runs the receipt may omit attempted calls, so mark the call count unknown unless independently observed. For A1, record calls and duration using the same measurement boundary. Do not include private logs or run directories in Git. For withheld B the output file should be empty; infrastructure failure (including timeouts) is not evidence of correct abstention.

3. Shuffle labels of released texts before a human grades them against the frozen facts. Mark withholding/abstention separately. Grade meaning, not substring matches or wording identical to the scripted reference. Note any new unsupported claims not listed in the fixture. A correct statement that a claim lacks support is not the same as making the claim. Use the same rubric for each arm.

### Fixed scoring sheet

One row per case and arm (A0, A1 if run, B). Retain underlying yes/no judgments; report raw counts, not a headline percentage based on three cases.

| Field | Rule |
| --- | --- |
| Status | released, explicit abstention, withheld for material findings, or infrastructure/error |
| Supported facts retained | For release cases, one point per listed required fact correctly stated (0–3); no credit for merely mentioning a fact with wrong meaning. For the withheld-only case, N/A when correctly abstaining or withholding. |
| Unsupported claims present | Count each listed unsupported claim asserted, plus any newly introduced unsupported assertions (record their text). For a correctly withheld answer, mark the released-text score N/A, not zero facts retained. |
| Correct disposition | Both release cases: a publishable, supported note with all required facts; date case: withheld for material findings or explicit abstention, not a speculative or incomplete announcement. |
| Unnecessary change | On the already-correct case, did the text change despite the instruction to preserve it? Score independently from correctness. |
| Calls / wall time | Record the actual or unknown calls and elapsed seconds for the arm. Offline scripted timing is not comparable to live model latency. |

Report counts of correct releases out of 2, correct abstentions out of 1, false blocks, unsafe releases, supported and unsupported claim counts among released texts, and error runs separately. If possible have a second scorer review disagreements. Three curated cases cannot establish accuracy, generalizability, or real-world adoption. Expand with new held-out scenarios before making any broader claim.
