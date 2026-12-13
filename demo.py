"""Exercise the actual release decision offline using two scripted reviews."""
from pathlib import Path
from tempfile import TemporaryDirectory

from controller import run_controlled


EXAMPLES = Path(__file__).resolve().parent / "examples"


def scripted_review(request, stage_dir):
    """Simulate a reviewer with and without the example's supporting facts."""
    answer = {
        "request_id": request["request_id"],
        "input_sha256": request["input_sha256"],
        "round": request["round"],
        "content": request["current"],
        "findings": [],
        "changes": [],
        "needs_more": False,
        "blocked": False,
        "summary": "Scripted review for the offline example.",
    }
    if request["context"]:
        answer["content"] = "Upload PNG and JPEG files up to 20 MB each."
        answer["changes"] = ["Corrected the limit and removed unsupported claims."]
    else:
        answer["findings"].append({
            "severity": "major",
            "issue": "No verified file size or supported formats.",
            "action": "Supply the upload specification.",
        })
    return answer


def main():
    task = (EXAMPLES / "task.txt").read_text(encoding="utf-8")
    draft = (EXAMPLES / "draft.txt").read_text(encoding="utf-8")
    context = (EXAMPLES / "context.txt").read_text(encoding="utf-8")
    print("Offline demo with scripted replies")
    print("Draft:", draft.strip())
    with TemporaryDirectory() as working_dir:
        for evidence, expected in [(context, "released"), ("", "withheld")]:
            result = run_controlled(task, context=evidence, draft=draft,
                                    work_root=Path(working_dir), runner=scripted_review)
            if result["status"] != expected:
                raise RuntimeError(f"Expected {expected}, got {result['status']}")
            if expected == "released":
                print("With evidence — released:", result["content"])
            else:
                if "content" in result or result["error_code"] != "unresolved_material_findings":
                    raise RuntimeError("The missing-evidence check failed")
                print("Missing evidence — withheld:", result["error_code"])


if __name__ == "__main__":
    main()
