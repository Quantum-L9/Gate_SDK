"""One implementation of tracing, at the SDK's own boundaries, configured by the deployment."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from gate_client_helpers import make_dispatch_config, make_gate_dispatch_packet
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from constellation_node_sdk import telemetry
from constellation_node_sdk.gate_authority import GateDispatchTransport
from constellation_node_sdk.gate_authority.dispatch import WorkerConnectionError
from constellation_node_sdk.runtime.app import create_node_app
from constellation_node_sdk.runtime.config import NodeRuntimeConfig
from constellation_node_sdk.runtime.handlers import clear_handlers, register_handler
from constellation_node_sdk.telemetry import execution_span, install_telemetry, sending_span
from constellation_node_sdk.trace_context import create_root_trace_context

WORKER = "enrichment-engine"
SECRET = "PLANTED-TEXT-THAT-MUST-NOT-LEAVE"
CALLER = {"traceparent": f"00-{'a' * 32}-{'b' * 16}-01"}


@pytest.fixture()
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """Record into memory through a provider of this test's own."""
    exporter = InMemorySpanExporter()
    provider = _provider_of(exporter)
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    yield exporter
    clear_handlers()


def _worker_config() -> NodeRuntimeConfig:
    dispatch = make_dispatch_config()
    return NodeRuntimeConfig(
        environment="test",
        node_name=WORKER,
        service_name=WORKER,
        service_version="1.0.0",
        dev_mode=True,
        require_signature=False,
        signing_algorithm="hmac-sha256",
        signing_key=None,
        allowed_actions=("converge",),
        gate_url="http://gate:8000",
        return_transport_errors=True,
        gate_node_name=dispatch.local_gate_node,
    )


def _provider_of(exporter: InMemorySpanExporter) -> TracerProvider:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider


class _OtherProcess(httpx.AsyncBaseTransport):
    """Run the worker with none of the caller's context, so only headers can link the spans."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await asyncio.create_task(
            self._inner.handle_async_request(request), context=contextvars.Context()
        )


def _transport() -> GateDispatchTransport:
    app = create_node_app(config=_worker_config(), auto_register_with_gate=False)
    worker = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return GateDispatchTransport(make_dispatch_config(), transport=_OtherProcess(worker))


async def _dispatch_from_gate(payload: dict[str, Any]) -> Any:
    with execution_span("gate", node="gate", headers=CALLER, root=True) as gate:
        packet = make_gate_dispatch_packet(target_node=WORKER, payload=payload)
        gate.packet(packet)
        response = await _transport().send_gate_authored_packet(
            packet=packet,
            target_node=WORKER,
            worker_base_url="http://worker:8000",
            trace_context=gate.trace_context,
        )
        gate.result("accepted")
        return response


def _by_kind(exporter: InMemorySpanExporter) -> tuple[ReadableSpan, ReadableSpan, ReadableSpan]:
    found = {span.name: span for span in exporter.get_finished_spans()}
    assert set(found) == {"gate converge", "send", "execute converge"}, found
    return found["gate converge"], found["send"], found["execute converge"]


@pytest.mark.asyncio
async def test_one_transaction_is_one_trace_from_gate_to_worker(
    spans: InMemorySpanExporter,
) -> None:
    @register_handler("converge")
    async def handle(_tenant: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"status": "completed"}

    await _dispatch_from_gate({"secret": SECRET})

    gate, send, worker = _by_kind(spans)
    # Gate roots the trace: the public caller's trace is never continued.
    assert gate.parent is None
    assert f"{gate.context.trace_id:032x}" != "a" * 32
    assert gate.context.trace_flags.sampled
    assert send.parent is not None and send.parent.span_id == gate.context.span_id
    assert worker.parent is not None and worker.parent.span_id == send.context.span_id
    assert worker.parent.is_remote
    assert len({span.context.trace_id for span in (gate, send, worker)}) == 1
    assert (gate.attributes or {})["l9.node"] == "gate"
    assert (send.attributes or {})["l9.target_node"] == WORKER
    assert (worker.attributes or {})["l9.status"] == "accepted"
    assert (worker.attributes or {})["l9.action"] == "converge"
    assert (worker.attributes or {})["l9.correlation_id"] == (gate.attributes or {})[
        "l9.correlation_id"
    ]
    assert SECRET not in "".join(span.to_json() for span in (gate, send, worker))


@pytest.mark.asyncio
async def test_a_failed_execution_keeps_the_class_and_never_the_text(
    spans: InMemorySpanExporter,
) -> None:
    @register_handler("converge")
    async def handle(_tenant: str, _payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError(SECRET)

    await _dispatch_from_gate({})

    _gate, _send, worker = _by_kind(spans)
    assert worker.status.status_code is trace.StatusCode.ERROR
    assert (worker.attributes or {})["error.type"]
    assert (worker.attributes or {})["l9.status"] == "returned_error_packet"
    assert not worker.events
    assert SECRET not in worker.to_json()


class _Declared(RuntimeError):
    problem = {"code": "NOT_ADMITTED", "message": SECRET}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({"status": "failed", "code": "OBJECT_NOT_FOUND", "detail": SECRET}, "OBJECT_NOT_FOUND"),
        ({"status": "failed", "detail": SECRET}, "handler_reported_failure"),
        (_Declared(SECRET), "NOT_ADMITTED"),
        (RuntimeError(SECRET), "RuntimeError"),
        ({"status": "completed"}, None),
    ],
)
async def test_a_failed_answer_says_why_with_the_nodes_own_code(
    spans: InMemorySpanExporter, answer: Any, why: str | None
) -> None:
    @register_handler("converge")
    async def handle(_tenant: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    await _dispatch_from_gate({})

    _gate, _send, worker = _by_kind(spans)
    assert (worker.attributes or {}).get("error.type") == why
    assert SECRET not in worker.to_json()


@pytest.mark.asyncio
async def test_an_unreachable_worker_fails_the_sending_span_and_keeps_its_error(
    spans: InMemorySpanExporter,
) -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(SECRET)

    with pytest.raises(WorkerConnectionError):
        await GateDispatchTransport(
            make_dispatch_config(), transport=httpx.MockTransport(refuse)
        ).send_gate_authored_packet(
            packet=make_gate_dispatch_packet(target_node=WORKER, payload={}),
            target_node=WORKER,
            worker_base_url="http://worker:8000",
        )
    (send,) = spans.get_finished_spans()
    assert send.status.status_code is trace.StatusCode.ERROR
    assert (send.attributes or {})["error.type"] == "WorkerConnectionError"
    assert SECRET not in send.to_json()


def test_an_execution_continues_the_callers_trace(spans: InMemorySpanExporter) -> None:
    with execution_span("execute", node=WORKER, headers=CALLER):
        pass
    (span,) = spans.get_finished_spans()
    assert span.parent is not None and f"{span.parent.span_id:016x}" == "b" * 16


def test_the_frameworks_span_becomes_the_executions_span(spans: InMemorySpanExporter) -> None:
    with trace.get_tracer("framework").start_as_current_span("POST /v1/execute"):
        with execution_span("execute", node=WORKER, headers=CALLER) as span:
            span.result("failed")
    (only,) = spans.get_finished_spans()
    assert only.instrumentation_scope is not None
    assert only.instrumentation_scope.name == "framework"
    assert (only.attributes or {})["l9.node"] == WORKER
    assert (only.attributes or {})["l9.status"] == "failed"


def test_a_request_is_one_server_span_that_holds_the_executions_facts(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever opens the span: this SDK, or FastAPI 0.162 and later, which adds inner spans."""
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: _provider_of(spans))
    app = create_node_app(config=_worker_config(), auto_register_with_gate=False)
    with TestClient(app) as client:
        assert client.post("/v1/execute", content=b"not json").status_code == 400
    (only,) = spans.get_finished_spans()
    assert only.kind is trace.SpanKind.SERVER
    assert (only.attributes or {})["l9.node"] == WORKER
    assert (only.attributes or {})["l9.status"] == "rejected"


@pytest.mark.parametrize("value", ["not-a-traceparent", f"00-{'0' * 32}-{'b' * 16}-01"])
def test_a_malformed_caller_context_starts_a_new_trace(
    spans: InMemorySpanExporter, value: str
) -> None:
    with execution_span("execute", node=WORKER, headers={"traceparent": value}):
        pass
    assert spans.get_finished_spans()[0].parent is None


def test_trace_headers_are_continued_but_never_added(spans: InMemorySpanExporter) -> None:
    with sending_span("send", target_node="gate", headers={"X-Admin-Token": "t"}) as (_s, sent):
        assert sent == {"X-Admin-Token": "t"}
    with sending_span("send", target_node="gate") as (_s, sent):
        assert sent is None
    with sending_span("send", target_node=WORKER, headers=CALLER) as (_s, sent):
        assert sent is not None and sent["traceparent"] != CALLER["traceparent"]
        assert sent["traceparent"].split("-")[1] == "a" * 32


def test_without_a_provider_nothing_changes() -> None:
    root = create_root_trace_context()
    headers = {"traceparent": root.traceparent}
    with execution_span("execute", node=WORKER, headers=headers) as span:
        assert span.trace_context is None
        span.result("failed")
    with sending_span("send", target_node=WORKER, headers=headers) as (_span, sent):
        assert sent == headers


def test_without_the_extra_nothing_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "_trace", None)
    with execution_span("execute", node=WORKER, headers=CALLER) as span:
        assert span.trace_context is None


def test_telemetry_stays_off_until_the_deployment_names_a_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    assert install_telemetry(service_name=WORKER) is False
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4317")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert install_telemetry(service_name=WORKER) is False


def test_a_setup_failure_is_logged_and_the_service_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_name: str) -> bool:
        raise RuntimeError("no")

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4317")
    monkeypatch.setattr(telemetry, "_install", broken)
    assert install_telemetry(service_name=WORKER) is False
    assert "runs without it" in caplog.text


def test_a_stopping_node_sends_its_last_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that ends on a signal runs no exit handler."""
    flushed: list[int] = []

    class Provider:
        def force_flush(self, timeout_millis: int) -> bool:
            flushed.append(timeout_millis)
            raise RuntimeError("a failed flush does not fail the shutdown")

    monkeypatch.setattr(trace, "get_tracer_provider", Provider)
    with TestClient(create_node_app(config=_worker_config(), auto_register_with_gate=False)):
        assert not flushed
    assert flushed == [5000]


def test_a_stopped_collector_is_reported_once_an_interval() -> None:
    quiet = telemetry._FirstOfEachInterval(60)
    record = logging.LogRecord("x", logging.ERROR, "", 0, "failed", None, None)
    assert [quiet.filter(record) for _ in range(3)] == [True, False, False]


def test_a_service_whose_collector_does_not_exist_runs_and_stops_promptly() -> None:
    """In its own process: the provider is global, and its exit handler is what is measured."""
    program = (
        "import time\n"
        "from opentelemetry import trace\n"
        "from constellation_node_sdk.telemetry import execution_span, install_telemetry\n"
        "assert install_telemetry(service_name='fallback')\n"
        "start = time.monotonic()\n"
        "for _ in range(5000):\n"
        "    with execution_span('execute', node='n') as span:\n"
        "        assert span.trace_context\n"
        "assert time.monotonic() - start < 5\n"
        "print(trace.get_tracer_provider().resource.attributes['service.name'])\n"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", program],
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
            "OTEL_SERVICE_NAME": "from-the-deployment",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "from-the-deployment"
    # A full queue, and still well inside the 30 seconds a deployment gives a service to stop.
    assert time.monotonic() - started < 15
    # A stopped collector is visible, and is not a flood.
    failures = done.stderr.count("Transient error") + done.stderr.count("Failed to export")
    assert failures == 1, done.stderr[:2000]
