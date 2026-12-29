# Draft Review Loop
[![M8ven Score](https://m8ven.ai/badge/mcp/umzioinfo-draft-review-loop-px2u6s?v=ab38786db5a15ca1799afe34c5295ead)](https://m8ven.ai/mcp/umzioinfo-draft-review-loop-px2u6s?s=readme).

Review a draft against a task and supplied evidence before passing it on to another program. A small Python controller calls the Codex CLI, checks each response and writes the reviewed text to standard output only when the review passes. Use it from the command line or as a local MCP tool.

[Deutsche Anleitung](README.de.md) · [Offline demo](demo.py) · [Test suite](tests)

## A release note with three mistakes

The [draft](examples/draft.txt) promises twice the speed, adds TIFF and sets a 50 MB limit. The [specification](examples/context.txt) only supports PNG and JPEG up to 20 MB. One live review of the included example returned this sentence:

> You can upload PNG and JPEG files up to 20 MB per file.

If the reviewer reports that evidence is missing and a major issue remains, the command exits with code `2` and an empty standard output. Your script can stop before it publishes anything.

## Try it offline

From the repository root, run these commands with Python 3.9 or later on macOS or Linux. The demo and tests use the standard library and require no account or network access.

```sh
python3 demo.py
python3 cli.py --status
python3 -m unittest discover -s tests
```

The demo feeds two scripted replies through the real controller. It shows a corrected result and a withheld result in a temporary directory. The status command describes local capabilities. It skips login checks.

For a three-case paired pilot and a fixed scoring sheet, see [the benchmark protocol](benchmarks/README.md). Run `python3 benchmark.py` offline to exercise the CLI with scripted responses; this is not a measurement of model accuracy.

## Review a real draft

Install the [Codex CLI](https://developers.openai.com/codex/cli/) and sign in with ChatGPT. Make sure `codex` is on your PATH. The tool also looks for the bundled CLI inside the macOS ChatGPT app. The example below uses your Codex allowance and sends the supplied text to OpenAI.

```sh
python3 cli.py --task-file examples/task.txt \
  --context-file examples/context.txt \
  --draft-file examples/draft.txt --show-receipt
```

Replace the example paths with your own UTF-8 files. The task can also come from standard input. Omit the draft to generate a first version in one extra call. State the output language in the task if you want to override the draft's language. Diagnostic messages are in German.

| Mode | Review calls | Total budget |
| --- | ---: | ---: |
| `standard` (default) | 1, plus 1 if a material issue warrants another review | 360 s |
| `gruendlich` (thorough) | 2 | 180 s |
| `streng` (strict) | 4 to 6 | 600 s |

The budget includes drafting. Use `--pilot` for a 60-second standard run. A standard call has 25 seconds to confirm startup. Each round sees the original task, supplied context, original draft and latest revision.

### Using the result in a script

- Check the exit code before using standard output. A successful review returns `0`. Input errors, unresolved major or critical findings, invalid replies and timeouts return `2`. A keyboard interrupt caught by the CLI can return `130`.
- Progress and optional receipt metadata go to standard error. The receipt links rounds using request IDs and SHA-256 digests. The controller re-reads the saved rounds and checks the chain before it releases the result.
- The model judges the text. It can miss mistakes. Supply your evidence and run any real tests separately. The review does not browse, execute the submitted code or evaluate media. The release decision applies only to this tool's output.

### Hand off a reviewed file locally

Directly redirecting to a filename with `> accepted.txt` truncates it before the review starts, even if the review later fails. The [file handoff example](examples/review_to_file.py) instead replaces a local file only after the actual CLI returns success and nonempty text. Try this handoff without a Codex account or model calls. From a repository checkout containing the example, run:

```sh
python3 -m unittest discover -s tests -p 'test_review_to_file.py' -v
```

These nine tests use temporary files and scripted reviews, including replacement after a successful review and preservation after a withheld review. They do not measure model quality.

For a real review, create a private directory from the repository root with `mkdir -m 700 private`. If it already exists, first verify that it is a directory you own, not a symlink, with owner-only permissions (700). Do not use a shared directory. Then run:

```sh
python3 examples/review_to_file.py --task-file examples/task.txt \
  --context-file examples/context.txt --draft-file examples/draft.txt \
  --output private/accepted.txt
```

This example makes a **live Codex review**, with the same data and allowance implications as above. If the review is withheld or fails, an earlier accepted file remains unchanged (or no file is created). Always check the current exit code before consuming that file: an earlier accepted result may be stale. Use a private local directory with one writer, keep the output out of Git, and do not point at an input file. This is a local handoff, not publication or a crash-recovery guarantee.

## Optional MCP connection

Add the following section to your Codex `config.toml`, replacing the example path with the absolute path to this checkout. See [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp).

```toml
[mcp_servers.draft_review_loop]
command = "python3"
args = ["/absolute/path/to/draft-review-loop/mcp_server.py"]
tool_timeout_sec = 660
```

Reconnect the server and call `status` first. A `ready` response means the local MCP server answered; it does not check your Codex login or model. Actual reviews use OpenAI, not a local model. The review tool is named `pruefe_ergebnis`. It accepts `task` and optional `context`, `draft` and `mode` strings. Each server process handles one review at a time. When the result is `withheld`, the tool omits the draft. Inspect the error code before deciding whether to retry.

## Data handling and compatibility

- Pass only information you intend to send for review. The controller uses the context you supply. It does not append your personal `AGENTS.md`. The CLI worker requests a read-only sandbox and disables tool access. It rejects unexpected execution events.
- For real runs, the controller retains plaintext inputs, intermediate replies, logs and receipts in `~/.draft-review-loop/runs/<run-id>/`. The run directory has owner-only permissions. Remove completed run folders when you no longer need them. Keep these records out of Git and bug reports.
- The CLI adapter reads model settings from the top level of the Codex configuration and requires an OpenAI model with ChatGPT login. It rejects custom providers and profile-based model selection. An existing Codex login and a compatible CLI are required for live reviews.
- The live example was exercised on macOS with Python 3.9.6 and Codex CLI 0.177.1. Flags and JSON events can vary by CLI version. The code uses POSIX permissions, process groups and hard links. The tests also use `ps`.

## Contributing

Try a real release note with a public specification. If a review misses a contradiction, share a minimal, anonymized example, expected result, OS, Python and CLI versions, and the error code if available. A regression test with a scripted response helps us reproduce the issue without using anyone's account. Run the offline suite before opening a pull request.

Independent community project. [MIT license](LICENSE).
