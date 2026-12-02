import json
from pathlib import Path

import pytest

from harness_workbench.faults import FaultInjector
from harness_workbench.tools import ToolRunner


def test_search_is_literal_bounded_and_restricted_to_imported_files(service):
    task = service.create_demo()
    task_id = task["id"]
    workspace = Path(service.store.task(task_id)["workspace"])
    runner = ToolRunner(service.store, task_id, workspace, FaultInjector(service.store, task_id))
    (workspace / "outside_snapshot.txt").write_text("confidential-fixture", encoding="utf-8")
    args = {"query": ".", "max_results": 1}

    first = runner.execute("search-1", "search_code", args)
    assert first["truncated"] is True
    assert len(first["matches"]) == 1
    assert "." in first["matches"][0]["text"]
    assert runner.execute("search-1", "search_code", args) == first
    assert json.loads(service.store.tool(task_id, "search-1")["result"]) == first

    assert not runner.execute("search-2", "search_code", {"query": "confidential-fixture"})[
        "matches"
    ]
    scoped = runner.execute(
        "search-3", "search_code", {"query": "RETURN", "under": "calculator.py"}
    )
    assert [(hit["path"], hit["line"]) for hit in scoped["matches"]] == [("calculator.py", 2)]
    with pytest.raises(ValueError, match="escapes"):
        runner.execute("search-4", "search_code", {"query": "return", "under": "../outside"})
    with pytest.raises(ValueError, match="max_results"):
        runner.execute("search-5", "search_code", {"query": "return", "max_results": 21})
