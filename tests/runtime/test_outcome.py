"""One answer is counted once, the same way in the metrics and on its span."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from constellation_node_sdk.runtime.app import create_node_app
from constellation_node_sdk.runtime.config import NodeRuntimeConfig
from constellation_node_sdk.runtime.handlers import clear_handlers, register_handler
from constellation_node_sdk.runtime.observability import (
    BOUNDED_RESULTS,
    REQUESTS_TOTAL,
    answer_result,
    bound_result,
)
from constellation_node_sdk.telemetry import execution_span
from constellation_node_sdk.transport.packet import create_transport_packet
from constellation_node_sdk.transport.provenance import RoutingProvenance

NODE = "outcome-node"
GET, MOVE = "state.get", "state.transition"

#: A store node's own words: the receipts of its writes, claims and acknowledgements, and the
#: answer to an operation inquiry.
RECEIPTS = {
    "committed": "accepted",
    "claimed": "accepted",
    "renewed": "accepted",
    "released": "accepted",
    "found": "accepted",
    "conflict": "rejected",
    "refused": "rejected",
    "not_found": "not_found",
}

#: Words other nodes answer with today, in the spelling they use.
WORKER_WORDS = {
    "healthy": "accepted",
    "SYNCED": "accepted",
    "WITHDRAWN": "accepted",
    "REINSTATED": "accepted",
    "VERSION_ADVANCED": "accepted",
    "INVALID_INPUT": "rejected",
    "all_rejected": "rejected",
    "degraded": "failed",
    "blocked": "failed",
    "unhealthy": "failed",
    "PROVIDER_UNAVAILABLE": "failed",
    "TRANSPORT_UNAVAILABLE": "failed",
    "LEDGER_UNAVAILABLE": "failed",
    "NOT_ACKNOWLEDGED": "failed",
}


@pytest.fixture()
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    yield exporter
    clear_handlers()


def _counts() -> dict[str, float]:
    return {
        name: REQUESTS_TOTAL.labels(service=NODE, result=name)._value.get()
        for name in BOUNDED_RESULTS
    }


def _answer(action: str, payload: dict[str, Any]) -> list[str]:
    """Send one request to a node that answers ``payload``; the classes that were counted."""
    clear_handlers()

    @register_handler(action)
    async def handle(_tenant: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return dict(payload)

    app = create_node_app(
        config=NodeRuntimeConfig(
            environment="test",
            node_name=NODE,
            service_name=NODE,
            service_version="1.0.0",
            dev_mode=True,
            require_signature=False,
            signing_algorithm="hmac-sha256",
            signing_key=None,
            allowed_actions=(action,),
            gate_url="http://gate:8000",
            return_transport_errors=True,
        ),
        auto_register_with_gate=False,
    )
    packet = create_transport_packet(
        action=action,
        payload={},
        tenant="tenant-a",
        destination_node=NODE,
        source_node="gate",
        reply_to="gate",
        provenance=RoutingProvenance(
            origin_kind="client",
            requested_action=action,
            resolved_by_gate=True,
            route_kind="external_ingress",
        ),
    )
    before = _counts()
    with TestClient(app) as client:
        response = client.post("/v1/execute", json=packet.model_dump_json_dict())
    assert response.status_code == 200, response.text
    assert response.json()["payload"] == payload  # counting never changes the answer
    return [name for name, value in _counts().items() if value > before[name]]


def _problem(code: str) -> dict[str, Any]:
    return {"status": "failed", "code": code}


@pytest.mark.parametrize(
    ("action", "payload", "counted", "is_error"),
    [
        *((MOVE, {"status": word}, counted, False) for word, counted in RECEIPTS.items()),
        *(
            ("converge", {"status": word}, counted, counted == "failed")
            for word, counted in WORKER_WORDS.items()
        ),
        # A read carries no status word of its own.
        (GET, {"payload_status": "present"}, "accepted", False),
        (GET, _problem("OBJECT_NOT_FOUND"), "not_found", False),
        # The same code elsewhere, and any other code, stays a failure.
        (MOVE, _problem("OBJECT_NOT_FOUND"), "failed", True),
        (GET, _problem("STORAGE_UNAVAILABLE"), "failed", True),
        (MOVE, _problem("OUTCOME_UNKNOWN"), "failed", True),
        (GET, {"status": "error"}, "failed", True),
        # A word nobody listed is neither good nor bad.
        (GET, {"status": "insufficient_data"}, "unknown", False),
        (GET, {"status": ""}, "accepted", False),
    ],
)
def test_an_answer_has_one_class_in_metrics_and_trace(
    spans: InMemorySpanExporter,
    action: str,
    payload: dict[str, Any],
    counted: str,
    is_error: bool,
) -> None:
    assert _answer(action, payload) == [counted]
    (span,) = [s for s in spans.get_finished_spans() if "l9.status" in (s.attributes or {})]
    attributes = span.attributes or {}
    assert attributes["l9.status"] == counted
    assert (span.status.status_code is trace.StatusCode.ERROR) is is_error
    # The node's own code stays on the span, also where the answer is no failure.
    assert attributes.get("error.type") == payload.get("code", attributes.get("error.type"))


@pytest.mark.parametrize(
    ("word", "is_error"),
    # What Gate counts a request as.
    [("completed", False), ("cached", False), ("not_found", False), ("failed", True)],
)
def test_gates_own_words_keep_their_meaning(
    spans: InMemorySpanExporter, word: str, is_error: bool
) -> None:
    with execution_span("gate", node="gate", root=True) as span:
        span.result(word)
    (only,) = spans.get_finished_spans()
    assert (only.attributes or {})["l9.status"] == word
    assert (only.status.status_code is trace.StatusCode.ERROR) is is_error
    assert (bound_result(word) == "failed") is is_error
    assert bound_result(word) != "unknown"


def test_every_class_is_bounded_and_no_unlisted_word_becomes_a_label() -> None:
    for word in (*RECEIPTS, "returned-error-packet", "anything else", "x" * 500):
        assert bound_result(word) in BOUNDED_RESULTS
        assert answer_result(action=GET, status=word, code=None) in BOUNDED_RESULTS


@pytest.mark.parametrize(
    "word",
    # Answers that nodes give today when they could not do the work.
    ["PROVIDER_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "NOT_ACKNOWLEDGED", "degraded"],
)
def test_a_failure_a_node_reports_in_its_own_word_stays_visible(
    spans: InMemorySpanExporter, word: str
) -> None:
    assert _answer(MOVE, {"status": word}) == ["failed"]
    (span,) = [s for s in spans.get_finished_spans() if "l9.status" in (s.attributes or {})]
    assert span.status.status_code is trace.StatusCode.ERROR
