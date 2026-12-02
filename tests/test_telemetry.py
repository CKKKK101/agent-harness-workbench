import json
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from harness_workbench.api import create_app
from harness_workbench.config import Settings
from harness_workbench.service import TaskService


def test_trace_survives_hard_exit_and_exposes_recovery_metrics(service):
    scope = "demo-recovery"
    private_text = "Specific private fixture instruction"
    service.memory.put(scope, "rule", private_text, kind="constraint")
    task_id = service.create_demo(fault="after_effect", memory_scope=scope)["id"]
    trace_id = service.telemetry.report(task_id)["trace_id"]
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from harness_workbench.config import Settings; "
                "from harness_workbench.service import TaskService; "
                "s = TaskService(Settings(data_dir=Path(sys.argv[1]))); "
                "s.run_sync(sys.argv[2], hard_crash=True)"
            ),
            str(service.settings.data_dir),
            task_id,
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert process.returncode == 86, process.stderr.decode(errors="replace")
    with TestClient(create_app(service.settings)) as client:
        before = client.get(f"/tasks/{task_id}/trace").json()
        assert before["trace_id"] == trace_id
        assert before["tools"]["outcomes"]["interrupted"] == 1
        assert (
            next(s for s in before["spans"] if s["name"] == "task.attempt")["duration_ms"] is None
        )
        restarted = client.app.state.service
        assert restarted.run_sync(task_id)["status"] == "succeeded"
        result = client.get(f"/tasks/{task_id}/trace").json()
        overview = client.get("/observability?mode=demo").json()
        empty = client.get("/observability?mode=openai").json()

    assert {s["trace_id"] for s in result["spans"]} == {trace_id}
    attempts = [s for s in result["spans"] if s["name"] == "task.attempt"]
    assert [s["attributes"]["outcome"] for s in attempts] == ["interrupted", "succeeded"]
    attempt_ids = {s["span_id"] for s in attempts}
    assert all(
        s["parent_id"] in attempt_ids for s in result["spans"] if s["name"].startswith("agent.")
    )
    assert result["recovery"]["success_rate"] == 1
    assert result["recovery"]["mean_ms"] > 0
    assert result["tools"]["retries"] == 0
    assert result["tools"]["reuses"] == 1
    assert result["retrieval"]["hit_rate"] == 1
    assert result["llm"]["count"] > 0 and result["llm"]["total_tokens"] is None
    assert private_text not in json.dumps(result)
    assert overview["tasks"]["completion_rate"] == 1 and empty["tasks"]["completion_rate"] is None


def test_otlp_http_exports_the_same_trace_without_user_content(tmp_path):
    delivered = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            request = ExportTraceServiceRequest.FromString(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            delivered.append((self.path, request))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        server = threading.Thread(target=receiver.serve_forever, daemon=True)
        server.start()
        endpoint = f"http://127.0.0.1:{receiver.server_port}/v1/traces"
        service = TaskService(replace(Settings(data_dir=tmp_path), otlp_traces_endpoint=endpoint))
        try:
            task = service.create_demo()
            final = service.run_sync(task["id"])
            assert final["status"] == "succeeded"
            trace_id = service.telemetry.report(task["id"])["trace_id"]
            assert service.telemetry.provider.force_flush(timeout_millis=5000)
        finally:
            service.close()
            receiver.shutdown()
            server.join(timeout=5)
    assert delivered and all(path == "/v1/traces" for path, _ in delivered)
    spans = [
        span
        for _, request in delivered
        for resource in request.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    assert {span.trace_id.hex() for span in spans} == {trace_id}
    assert {span.name for span in spans} >= {
        "task.attempt",
        "agent.model",
        "agent.tool",
        "task.state",
    }
    assert "calculator.py" not in str(delivered)
