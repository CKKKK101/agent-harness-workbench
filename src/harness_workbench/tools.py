"""Narrow coding tools with durable intents and hash-reconciled file recovery.

Workspace path checks are directory isolation, NOT an OS sandbox for Python tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from .execution import run_supervised, wait_for_test_cleanup
from .faults import FaultInjector, RecoveryConflict, UncertainExecution
from .store import Store, encode
from .test_manifest import framework, is_test, manifest, protected

TOOL_NAMES = {"search_code", "inspect_file", "replace_text", "run_tests"}
MAX_FILE_BYTES = 256_000
MAX_SEARCH_RESULTS = 20
SEARCH_SNIPPET_CHARS = 180
WORKSPACE_EXCLUSIONS = {"__pycache__", ".pytest_cache", ".ruff_cache"}
INTERNAL_PATHS = {".git", ".env", ".workbench"}


def excluded_path(relative: Path) -> bool:
    return any(part in WORKSPACE_EXCLUSIONS for part in relative.parts) or any(
        part.startswith(".harness-write-") for part in relative.parts
    )


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_path(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute() or "\\" in relative or ":" in relative:
        raise ValueError("Use a relative POSIX path inside the task workspace")
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()) or candidate == root.resolve():
        raise ValueError("Path escapes the task workspace")
    if any(p in INTERNAL_PATHS for p in Path(relative).parts) or excluded_path(Path(relative)):
        raise ValueError("Access to internal/credential paths is disabled")
    return candidate


def read_bytes(path: Path) -> bytes:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"File exceeds {MAX_FILE_BYTES} bytes")
    return path.read_bytes()


def workspace_digest(root: Path) -> str:
    """Fingerprint source inputs, excluding generated caches. Used for result verification."""
    entries = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if excluded_path(rel):
            continue
        if p.is_symlink():
            raise ValueError("Symbolic links are not supported in task workspaces")
        if p.is_file():
            entries.append((rel.as_posix(), digest(read_bytes(p))))
    return digest(encode(entries).encode())


def atomic_write(path: Path, data: bytes, *, expected_sha256: str | None = None):
    """Same-directory replacement prevents partial file contents after process death."""
    fd, name = tempfile.mkstemp(prefix=".harness-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Best-effort final check, NOT an atomic compare-and-swap with os.replace.
        # All cooperating writers must hold the task lock; external writes are unsupported.
        if expected_sha256 is not None and digest(read_bytes(path)) != expected_sha256:
            raise RecoveryConflict("File changed while preparing replacement; write blocked")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class ToolRunner:
    def __init__(
        self,
        store: Store,
        task_id: str,
        workspace: Path,
        faults: FaultInjector,
        *,
        timeout: int = 20,
        retry_uncertain_tests: bool = False,
    ):
        self.store, self.task_id, self.workspace, self.faults = store, task_id, workspace, faults
        self.timeout = timeout
        self.retry_uncertain_tests = retry_uncertain_tests

    @property
    def test_lease(self) -> Path:
        return self.store.path.parent / "locks" / f"{self.task_id}.tests.lock"

    def execute(self, call_id: str, name: str, args: dict) -> dict:
        wait_for_test_cleanup(self.test_lease)
        if name not in TOOL_NAMES:
            raise ValueError(f"Tool not enabled for this workbench: {name}")
        row = self.store.tool(self.task_id, call_id)
        if row:
            if row["name"] != name or row["arguments"] != encode(args):
                raise RecoveryConflict("Tool-call ID was reused with different arguments")
            if row["state"] == "succeeded":
                self.store.tool_reused(self.task_id, call_id, "durable_result")
                return json.loads(row["result"])
            prepared = json.loads(row["prepared"])
            if name == "run_tests" and row["state"] == "started":
                if not self.retry_uncertain_tests:
                    raise UncertainExecution(
                        "Previous test execution has no durable result. Inspect its effects, "
                        "then resume with retry_uncertain_tests=true if safe."
                    )
                prepared["fingerprint"] = workspace_digest(self.workspace)
                self.store.event(self.task_id, "tool.retry_authorized", {"call_id": call_id})
        else:
            prepared = self._prepare(name, args)
            self.store.prepare(self.task_id, call_id, name, args, prepared)

        if name == "replace_text":
            self.faults.hit("after_prepare")
            path = safe_path(self.workspace, args["path"])
            current_hash = digest(read_bytes(path))
            if current_hash == prepared["after_hash"]:
                result = prepared["result"] | {"reconciled": True}
                self.store.tool_reused(self.task_id, call_id, "file_already_matches_intent")
            elif current_hash == prepared["before_hash"]:
                self.store.tool_started(self.task_id, call_id)
                atomic_write(
                    path,
                    prepared["content"].encode("utf-8"),
                    expected_sha256=prepared["before_hash"],
                )
                self.faults.hit("after_effect")
                result = prepared["result"]
            else:
                raise RecoveryConflict(
                    f"{args['path']} matches neither the saved before nor after hash; "
                    "manual changes were preserved. Create a new task after inspection."
                )
        elif name == "search_code":
            self.store.tool_started(self.task_id, call_id)
            result = self._search(prepared)
        elif name == "inspect_file":
            result = self._inspect(args)
            self.store.tool_started(self.task_id, call_id)
        else:
            self.store.tool_started(self.task_id, call_id)
            self.faults.hit("after_test_started")
            result = self._run_tests(args["target"], prepared["fingerprint"])

        self.store.tool_done(self.task_id, call_id, result)
        if name == "replace_text":
            self.faults.hit("after_journal")
        return result

    def _prepare(self, name: str, args: dict) -> dict:
        if name == "search_code":
            query = args["query"].strip()
            if not query or len(query) > 120 or "\n" in query or "\r" in query:
                raise ValueError("Search query must contain 1–120 characters on one line")
            max_results = args.get("max_results", 12)
            if not 1 <= max_results <= MAX_SEARCH_RESULTS:
                raise ValueError("max_results must be between 1 and 20")
            under = args.get("under", "").rstrip("/")
            if args.get("under"):
                scope = safe_path(self.workspace, args["under"])
                under = scope.relative_to(self.workspace.resolve()).as_posix()
            return {"query": query, "under": under, "max_results": max_results}
        if name == "run_tests":
            target = args["target"]
            if not is_test(target):
                raise ValueError("target must be one relative test_*.py or *_test.py path")
            safe_path(self.workspace, target).stat()
            return {"fingerprint": workspace_digest(self.workspace)}
        if name == "inspect_file":
            start, end = args.get("start_line"), args.get("end_line")
            if (start is not None and start < 1) or (end is not None and end < (start or 1)):
                raise ValueError("Use a valid 1-based inclusive line range")
            safe_path(self.workspace, args["path"]).stat()
            return {}
        path = safe_path(self.workspace, args["path"])
        before = read_bytes(path)
        if protected(args["path"]):
            raise ValueError("Test fixtures are read-only; fix application code instead")
        if digest(before) != args["expected_sha256"]:
            raise ValueError("File changed since inspection; inspect it again before editing")
        text = before.decode("utf-8")
        if not args["old"] or text.count(args["old"]) != 1:
            raise ValueError("old text must occur exactly once; inspect the file again")
        after = text.replace(args["old"], args["new"], 1).encode("utf-8")
        if len(after) > MAX_FILE_BYTES:
            raise ValueError("Replacement would exceed the file size limit")
        return {
            "before_hash": digest(before),
            "after_hash": digest(after),
            "content": after.decode("utf-8"),
            "result": {"path": args["path"], "sha256": digest(after), "changed": before != after},
        }

    def _search(self, prepared: dict) -> dict:
        query, under, limit = (prepared[k] for k in ("query", "under", "max_results"))
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        matches = []
        skipped = 0
        # The import already bounds file count and excludes local credentials.
        # Search current contents, since a previous edit may have changed a hit.
        for name in sorted(self.store.source_files(self.task_id)):
            if under and name != under and not name.startswith(under + "/"):
                continue
            try:
                source = read_bytes(safe_path(self.workspace, name)).decode("utf-8")
            except (OSError, ValueError):
                skipped += 1
                continue
            for line_number, line in enumerate(source.splitlines(), 1):
                match = pattern.search(line)
                if match is None:
                    continue
                if len(matches) == limit:
                    return {
                        "query": query, "matches": matches, "truncated": True, "skipped": skipped
                    }
                start = max(0, match.end() - SEARCH_SNIPPET_CHARS + 30)
                snippet = line[start : start + SEARCH_SNIPPET_CHARS]
                matches.append({"path": name, "line": line_number, "text": snippet})
        return {"query": query, "matches": matches, "truncated": False, "skipped": skipped}

    def _inspect(self, args: dict) -> dict:
        data = read_bytes(safe_path(self.workspace, args["path"]))
        content = data.decode("utf-8")
        result = {"path": args["path"], "sha256": digest(data)}
        start, end = args.get("start_line"), args.get("end_line")
        if start is None and end is None:
            return result | {"content": content}
        lines = content.splitlines(keepends=True)
        first = start or 1
        if first > len(lines):
            raise ValueError(f"Start line exceeds the file length ({len(lines)} lines)")
        last = min(end or first + 79, len(lines))
        return result | {
            "content": "".join(lines[first - 1 : last]),
            "start_line": first,
            "end_line": last,
            "total_lines": len(lines),
        }

    def acceptance(self, original: dict[str, str]) -> dict:
        """Harness-owned suite; the agent cannot choose its scope or cached call ID."""
        wait_for_test_cleanup(self.test_lease)
        targets = manifest(original)
        if not targets:
            raise RecoveryConflict("No original test manifest; create a new task")
        for target in (name for name in original if protected(name)):
            path = safe_path(self.workspace, target)
            if not path.is_file() or read_bytes(path).decode("utf-8") != original[target]:
                raise RecoveryConflict("Original acceptance tests changed; verification blocked")
        call_id = "harness:acceptance:v1"
        row = self.store.tool(self.task_id, call_id)
        args = {"targets": targets, "scope": "original_test_manifest_v1"}
        if row:
            if row["name"] != "harness_acceptance" or row["arguments"] != encode(args):
                raise RecoveryConflict("Acceptance manifest or reserved call ID changed")
            if row["state"] == "succeeded":
                return json.loads(row["result"])
            if row["state"] == "started" and not self.retry_uncertain_tests:
                raise UncertainExecution(
                    "Previous test execution (Harness acceptance) has no durable result; "
                    "explicit retry required"
                )
        else:
            self.store.prepare(
                self.task_id,
                call_id,
                "harness_acceptance",
                args,
                {"fingerprint": workspace_digest(self.workspace)},
            )
        fingerprint = workspace_digest(self.workspace)
        self.store.tool_started(self.task_id, call_id)
        command = self._test_command(targets, original)
        result = self._run_tests(None, fingerprint, command=command) | {"targets": targets}
        self.store.tool_done(self.task_id, call_id, result)
        return result

    def _run_tests(self, target: str | None, fingerprint: str, *, command=None) -> dict:
        command = command or self._test_command([target], self.store.source_files(self.task_id))
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LANG"}
        }
        env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        execution = run_supervised(command, self.workspace, env, self.timeout, self.test_lease)
        tail, size = execution["output"], execution["output_bytes"]
        after = workspace_digest(self.workspace)
        # Older unittest versions can exit 0 without tests: require a non-zero count.
        matched = re.search(r"Ran (\d+) tests?", tail)
        count = int(matched.group(1)) if matched else 0
        summary = re.search(r"HARNESS_TEST_COUNT=(\d+)", tail)
        if summary:
            count = int(summary.group(1))
        return {
            "returncode": execution["returncode"],
            "timed_out": execution["timed_out"],
            "output": tail,
            "output_bytes": size,
            "tests_run": count,
            "fingerprint": after,
            "inputs_unchanged": after == fingerprint,
            "verified": execution["returncode"] == 0 and count > 0 and after == fingerprint,
        }

    @staticmethod
    def _test_command(targets: list[str], original: dict[str, str]) -> list[str]:
        return [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("test_suite.py")),
            "--" + framework(original),
            *("./" + target for target in targets),
        ]
