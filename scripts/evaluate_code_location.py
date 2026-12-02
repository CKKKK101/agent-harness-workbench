"""Run small multi-file repair cases through the real model and record the results."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass, replace
from pathlib import Path

from harness_workbench.config import Settings
from harness_workbench.models import create_model
from harness_workbench.service import TaskService


@dataclass(frozen=True)
class Case:
    name: str
    prompt: str
    target: str
    files: dict[str, str]
    old: str
    new: str


def _case(name, prompt, target, implementation, example, old, new):
    module = target.removesuffix(".py").replace("/", ".")
    regression = textwrap.dedent(example).strip()
    files = {
        target: textwrap.dedent(implementation).lstrip(),
        "helpers/labels.py": "def label(value):\n    return str(value).strip()\n",
        "helpers/report.py": "def render(count):\n    return f'{count} items'\n",
        "test_behavior.py": (
            f"import unittest\nfrom {module} import calculate\n"
            "from helpers.report import render\n\n\n"
            "class BehaviorTests(unittest.TestCase):\n"
            f"{textwrap.indent(regression, '    ')}\n\n"
            "    def test_report(self):\n        self.assertEqual(render(2), '2 items')\n"
        ),
    }
    return Case(name, prompt, target, files, old, new)


CASES = (
    _case(
        "fee",
        "Checkout undercharges when a positive service fee is applied. Fix the amount "
        "calculation while preserving the existing public interface.",
        "domain/totals.py",
        """
        def calculate(subtotal, fee):
            return subtotal - fee
        """,
        """
        def test_fee(self):
            self.assertEqual(calculate(12, 3), 15)
            self.assertEqual(calculate(0, 3), 3)
            self.assertEqual(calculate(12, 0), 12)
        """,
        "subtotal - fee",
        "subtotal + fee",
    ),
    _case(
        "cutoff",
        "A rewards tier should be granted as soon as the required points are reached. "
        "Users who hit the exact threshold are currently rejected.",
        "domain/eligibility.py",
        """
        def calculate(points, threshold):
            return points > threshold
        """,
        """
        def test_threshold(self):
            self.assertTrue(calculate(100, 100))
            self.assertTrue(calculate(101, 100))
            self.assertFalse(calculate(99, 100))
        """,
        "points > threshold",
        "points >= threshold",
    ),
    _case(
        "label-order",
        "A report should show each label once, in the order it first appeared. "
        "Repeated values should not reorder the labels.",
        "domain/unique_labels.py",
        """
        def calculate(labels):
            return sorted(set(labels))
        """,
        """
        def test_labels(self):
            self.assertEqual(calculate(['b', 'a', 'b', 'c', 'a']), ['b', 'a', 'c'])
            self.assertEqual(calculate([]), [])
        """,
        "sorted(set(labels))",
        "list(dict.fromkeys(labels))",
    ),
)


def _run_fixture(files: dict[str, str], directory: Path):
    for name, content in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover"],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def fixture_results(case: Case, directory: Path) -> dict:
    before = _run_fixture(case.files, directory / "before")
    after = _run_fixture(
        case.files | {case.target: case.files[case.target].replace(case.old, case.new)},
        directory / "oracle",
    )
    valid = before.returncode == 1 and "AssertionError" in before.stderr and after.returncode == 0
    return {
        "before_returncode": before.returncode,
        "oracle_returncode": after.returncode,
        "fixture_valid": valid,
    }


def model_result(service: TaskService, case: Case) -> dict:
    task = service.create_task(case.prompt, case.files, mode="openai")
    task_id = task["id"]
    started = time.monotonic()
    error_type = None
    try:
        service.run_sync(task_id)
    except Exception as exc:
        error_type = type(exc).__name__
    final = service.get(task_id)
    modifications = [
        item for item in service.diff(task_id)["files"] if item["change"] != "unchanged"
    ]
    changed = [item["path"] for item in modifications]
    calls = []
    for row in service.store.tools(task_id):
        args = json.loads(row["arguments"])
        result = json.loads(row["result"]) if row["result"] else {}
        calls.append(
            {
                "tool": row["name"],
                "call_id": row["call_id"],
                "state": row["state"],
                "arguments": {key: args[key] for key in ("path", "query", "target") if key in args},
                "result": {
                    key: result[key]
                    for key in ("verified", "tests_run", "truncated", "returncode", "timed_out")
                    if key in result
                },
                "hit_paths": sorted({hit["path"] for hit in result.get("matches", [])}),
            }
        )
    return {
        "task_id": task_id,
        "status": final["status"],
        "error": final["error"],
        "error_type": error_type,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "changed_files": changed,
        "modifications": modifications,
        "read_target": any(
            call["tool"] == "inspect_file"
            and call["state"] == "succeeded"
            and call["arguments"].get("path") == case.target
            for call in calls
        ),
        "only_target_changed": changed == [case.target],
        "verified": final["status"] == "succeeded",
        "calls": calls,
        "input_errors": [
            event["payload"]
            for event in service.store.events(task_id)
            if event["kind"] == "tool.input_error"
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-fixtures", action="store_true", help="Verify cases without a model"
    )
    parser.add_argument("--output", type=Path, default=Path("artifacts/code-location.json"))
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    settings = Settings.from_env()
    if not args.check_fixtures:
        try:
            create_model("openai")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="harness-code-location-") as tmp:
        directory = Path(tmp)
        service = (
            None
            if args.check_fixtures
            else TaskService(replace(settings, data_dir=directory / "runtime"))
        )
        results = []
        try:
            for case in CASES:
                result = {"case": case.name, "expected_file": case.target}
                result.update(fixture_results(case, directory / case.name))
                if service and result["fixture_valid"]:
                    result.update(model_result(service, case))
                results.append(result)
                print(f"{case.name}: {result.get('status', result['fixture_valid'])}", flush=True)
        finally:
            if service:
                service.close()

    report = {"mode": "fixtures" if args.check_fixtures else "live-model", "cases": results}
    if not args.check_fixtures:
        report["model"] = os.environ["OPENAI_MODEL"]
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    passed = all(
        r["fixture_valid"]
        and (
            args.check_fixtures
            or (r.get("verified") and r.get("read_target") and r.get("only_target_changed"))
        )
        for r in results
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
