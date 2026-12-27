"""Example: replace a local handoff file only after a successful review."""

import argparse
import io
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cli import main as review_main


def main(argv=None, *, review=review_main):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-file", required=True, type=Path)
    parser.add_argument("--context-file", required=True, type=Path)
    parser.add_argument("--draft-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    target = args.output
    inputs = (args.task_file, args.context_file, args.draft_file)

    # This example assumes a private, existing directory and one writer.
    # Refuse accidental replacement of an input (including hard-link aliases).
    try:
        if not target.parent.is_dir() or target.is_symlink():
            raise ValueError("Output must be in an existing directory, not a symlink.")
        if target.exists() and not target.is_file():
            raise ValueError("Output must be a regular file.")
        for source in inputs:
            if source.resolve() == target.resolve() or (
                target.exists() and source.exists() and source.samefile(target)
            ):
                raise ValueError("Output must not be an input file.")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Invalid handoff path: {error}", file=sys.stderr)
        return 2

    # Only the actual CLI's reviewed text goes into this private buffer.
    output = io.StringIO()
    try:
        code = review(
            ["--task-file", str(args.task_file),
             "--context-file", str(args.context_file),
             "--draft-file", str(args.draft_file)],
            stdout=output,
        )
    except KeyboardInterrupt:
        return 130
    if code != 0:
        return code
    text = output.getvalue()
    if not text.strip():
        print("No reviewed text returned; handoff unchanged.", file=sys.stderr)
        return 2

    # A same-directory temporary file makes the final rename atomic on the
    # supported local filesystems. It is not crash-durable storage or publishing.
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent,
            prefix=".draft-review-", delete=False,
        ) as stream:
            staged = Path(stream.name)
            stream.write(text)
        os.replace(staged, target)
        staged = None
    except OSError:
        print("Could not save reviewed text; handoff unchanged.", file=sys.stderr)
        return 2
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                print(f"Could not remove temporary handoff: {staged}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
