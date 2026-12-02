"""OpenTelemetry spans persisted locally, with optional OTLP/HTTP export."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections import Counter
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import SpanContext, Status, StatusCode, TraceFlags

LOG = logging.getLogger(__name__)


class SQLiteSpanProcessor(SpanProcessor):
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS trace_spans (
                    span_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, task_id TEXT NOT NULL,
                    parent_id TEXT, name TEXT NOT NULL, start_ns INTEGER NOT NULL,
                    end_ns INTEGER, attributes TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS trace_task ON trace_spans(task_id, start_ns);
            """)

    def on_start(self, span, parent_context=None):
        task_id = span.attributes["task.id"]
        context = span.get_span_context()
        try:
            with self.store.connect() as db:
                db.execute(
                    "INSERT INTO trace_spans VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        f"{context.span_id:016x}",
                        f"{context.trace_id:032x}",
                        task_id,
                        f"{span.parent.span_id:016x}" if span.parent else None,
                        span.name,
                        span.start_time,
                        json.dumps(dict(span.attributes)),
                    ),
                )
        except sqlite3.Error:
            LOG.warning("Could not persist telemetry span start")

    def on_end(self, span):
        try:
            with self.store.connect() as db:
                db.execute(
                    "UPDATE trace_spans SET end_ns=?, attributes=? WHERE span_id=?",
                    (
                        span.end_time,
                        json.dumps(dict(span.attributes)),
                        f"{span.context.span_id:016x}",
                    ),
                )
        except sqlite3.Error:
            LOG.warning("Could not persist telemetry span end")


class Telemetry:
    def __init__(self, store, endpoint: str | None = None):
        self.store = store
        self._roots_lock = threading.Lock()
        self.provider = TracerProvider(
            resource=Resource.create({"service.name": "harness-studio"}),
            sampler=ALWAYS_ON,
            shutdown_on_exit=False,
        )
        self.provider.add_span_processor(SQLiteSpanProcessor(store))
        if endpoint:
            self.provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
            )
        self.tracer = self.provider.get_tracer("harness_workbench")

    def _root(self, task_id):
        # Called on task creation, or lazily under the task lock for older tasks.
        with self._roots_lock:
            try:
                with self.store.connect() as db:
                    row = db.execute(
                        "SELECT trace_id, span_id FROM trace_spans WHERE task_id=? "
                        "AND name='task.registered' ORDER BY start_ns LIMIT 1",
                        (task_id,),
                    ).fetchone()
            except sqlite3.Error:
                LOG.warning("Could not load persisted trace context")
                row = None
            if row:
                return SpanContext(
                    trace_id=int(row["trace_id"], 16),
                    span_id=int(row["span_id"], 16),
                    is_remote=False,
                    trace_flags=TraceFlags(TraceFlags.SAMPLED),
                )
            with self.tracer.start_as_current_span(
                "task.registered",
                context=trace.set_span_in_context(trace.INVALID_SPAN),
                attributes={"task.id": task_id},
            ) as span:
                return span.get_span_context()

    @contextmanager
    def span(self, task_id, name, attributes=None):
        current = trace.get_current_span()
        if getattr(current, "attributes", {}).get("task.id") == task_id:
            parent = current
        else:
            parent = trace.NonRecordingSpan(self._root(task_id))
        with self.tracer.start_as_current_span(
            name,
            context=trace.set_span_in_context(parent),
            attributes={"task.id": task_id, **(attributes or {})},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except Exception as exc:
                span.set_attribute("error.type", type(exc).__name__)
                outcome(span, "failed")
                raise

    def abandon(self, task_id):
        # Only while exclusively holding the task lock. A dead process could not end its spans.
        try:
            with self.store.connect() as db:
                rows = db.execute(
                    "SELECT span_id, attributes FROM trace_spans "
                    "WHERE task_id=? AND end_ns IS NULL",
                    (task_id,),
                ).fetchall()
                db.executemany(
                    "UPDATE trace_spans SET attributes=? WHERE span_id=?",
                    [
                        (
                            json.dumps(json.loads(row["attributes"]) | {"outcome": "interrupted"}),
                            row["span_id"],
                        )
                        for row in rows
                    ],
                )
        except sqlite3.Error:
            LOG.warning("Could not reconcile interrupted telemetry")

    def report(self, task_id=None, *, mode=None):
        task_where, params = ("WHERE id=?", (task_id,)) if task_id else ("", ())
        if mode:
            task_where, params = "WHERE model_mode=?", (mode,)
        span_where = "WHERE task_id IN (SELECT id FROM tasks " + task_where + ")" if params else ""
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM trace_spans " + span_where + " ORDER BY start_ns, span_id", params
            ).fetchall()
            tasks = db.execute("SELECT status FROM tasks " + task_where, params).fetchall()
        spans = []
        for row in rows:
            attributes = json.loads(row["attributes"])
            duration = (row["end_ns"] - row["start_ns"]) / 1_000_000 if row["end_ns"] else None
            spans.append(dict(row) | {"attributes": attributes, "duration_ms": duration})
        result = summarize(spans, Counter(task["status"] for task in tasks))
        if task_id:
            result.update(trace_id=spans[0]["trace_id"] if spans else None, spans=spans)
        return result


@contextmanager
def observe(store, task_id, name, attributes=None):
    if store.telemetry is None:
        yield trace.INVALID_SPAN
        return
    with store.telemetry.span(task_id, name, attributes) as span:
        yield span


def outcome(span, value):
    span.set_attribute("outcome", value)
    if value in {"failed", "blocked", "interrupted"}:
        span.set_status(Status(StatusCode.ERROR))


def model_usage(span, response):
    usage = [m.usage_metadata for m in response.result if getattr(m, "usage_metadata", None)]
    for field in ("input_tokens", "output_tokens", "total_tokens"):
        values = [u[field] for u in usage if isinstance(u.get(field), int) and u[field] >= 0]
        if values:
            span.set_attribute(f"model.{field}", sum(values))


def tool_counter(name):
    span = trace.get_current_span()
    if getattr(span, "name", None) == "agent.tool":
        span.set_attribute(name, span.attributes.get(name, 0) + 1)


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def _tally(spans):
    outcomes = Counter(s["attributes"].get("outcome", "running") for s in spans)
    durations = [s["duration_ms"] for s in spans if s["duration_ms"] is not None]
    return {
        "count": len(spans),
        "outcomes": dict(outcomes),
        "mean_ms": round(sum(durations) / len(durations), 2) if durations else None,
    }


def summarize(spans, tasks):
    by_name = {}
    for span in spans:
        by_name.setdefault(span["name"], []).append(span)
    models = by_name.get("agent.model", [])
    tools = by_name.get("agent.tool", [])
    retrievals = by_name.get("agent.retrieval", [])
    recoveries = [s for s in by_name.get("task.attempt", []) if s["attributes"]["attempt"] > 1]

    def count(items, attr):
        return sum(s["attributes"].get(attr, 0) for s in items)

    def finished(tally):
        return tally["count"] - tally["outcomes"].get("running", 0)

    tool_stats, retrieval_stats, recovery_stats = map(_tally, (tools, retrievals, recoveries))
    successes = tool_stats["outcomes"].get("succeeded", 0)
    failures = tool_stats["outcomes"].get("failed", 0)
    hits = count(retrievals, "retrieval.hit")
    observed_retrievals = sum("retrieval.hit" in s["attributes"] for s in retrievals)
    return {
        "llm": _tally(models)
        | {
            field: count(models, f"model.{field}")
            if any(f"model.{field}" in s["attributes"] for s in models)
            else None
            for field in ("input_tokens", "output_tokens", "total_tokens")
        }
        | {"usage_reported": sum("model.total_tokens" in s["attributes"] for s in models)},
        "tools": tool_stats
        | {
            "success_rate": _rate(successes, successes + failures),
            "failure_rate": _rate(failures, successes + failures),
            "retries": count(tools, "tool.retries"),
            "reuses": count(tools, "tool.reuses"),
        },
        "tasks": {
            "outcomes": dict(tasks),
            "steps": len(models) + len(tools),
            "completion_rate": _rate(tasks["succeeded"], tasks["succeeded"] + tasks["failed"]),
        },
        "retrieval": retrieval_stats
        | {
            "hits": hits,
            "observed": observed_retrievals,
            "hit_rate": _rate(hits, observed_retrievals),
        },
        "recovery": recovery_stats
        | {
            "success_rate": _rate(
                recovery_stats["outcomes"].get("succeeded", 0), finished(recovery_stats)
            ),
        },
    }
