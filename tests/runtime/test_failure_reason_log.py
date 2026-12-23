"""Lane SDK-ERRLOG-2: the node logs why it refused a packet.

The failure packet still carries only the error class name (or the declared
``problem`` code) unless ``L9_EXPOSE_INTERNAL_ERRORS`` is true; the reason is
logged on the node at warning level, with per-run secrets redacted.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from constellation_node_sdk.runtime.app import create_node_app
from constellation_node_sdk.runtime.config import NodeRuntimeConfig
from constellation_node_sdk.runtime.failure_log import REDACTED, redact_reason
from constellation_node_sdk.runtime.handlers import clear_handlers, register_handler
from constellation_node_sdk.runtime.lifecycle import NoOpLifecycle
from constellation_node_sdk.transport.packet import create_transport_packet
from constellation_node_sdk.transport.provenance import RoutingProvenance

LOGGER_NAME = "constellation_node_sdk.runtime.failure_log"
# Generated-looking test values; none is a real credential.
SIGNING_KEY = "seam-signing-" + "7f3a9c" * 6
PEER_KEY = "peer-shared-" + "b81e4d" * 6
ADMIN_TOKEN = "admin-" + "Qw3rTy" * 5


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def captured() -> Iterator[_Capture]:
    """A handler on the failure logger itself: the node app reconfigures root logging."""
    handler = _Capture()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)


class _Refused(Exception):
    """An application error with a declared problem (the SDK's structured contract)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.problem = {"code": "row_refused", "message": "the row was refused"}


def _config(**overrides: Any) -> NodeRuntimeConfig:
    values: dict[str, Any] = {
        "environment": "test",
        "node_name": "worker-a",
        "service_name": "worker-a",
        "service_version": "1.0.0",
        "dev_mode": True,
        "require_signature": False,
        "expose_internal_errors": False,
        "return_transport_errors": True,
        "signing_algorithm": "hmac-sha256",
        "signing_key": SIGNING_KEY,
        "signing_key_id": "worker-a-key",
        "verifying_keys": {"peer": PEER_KEY},
        "allowed_actions": ("explode",),
        "allowed_packet_types": ("request",),
        "gate_url": "http://gate:8000",
        "host": "127.0.0.1",
        "port": 8002,
    }
    values.update(overrides)
    return NodeRuntimeConfig(**values)


def _execute(
    error: Exception, *, correlation_id: str | None = None, **config_overrides: Any
) -> tuple[Any, dict[str, Any]]:
    clear_handlers()

    @register_handler("explode")
    async def handle_explode(_tenant: str, _payload: dict) -> dict:
        raise error

    app = create_node_app(
        service_name="worker-a",
        version="1.0.0",
        lifecycle_hook=NoOpLifecycle(),
        config=_config(**config_overrides),
        auto_register_with_gate=False,
    )
    packet = create_transport_packet(
        action="explode",
        payload={"entity_id": "42"},
        tenant="tenant-a",
        destination_node="worker-a",
        source_node="gate",
        reply_to="gate",
        correlation_id=correlation_id,
        provenance=RoutingProvenance(
            origin_kind="client",
            requested_action="explode",
            resolved_by_gate=True,
            route_kind="external_ingress",
        ),
    )
    with TestClient(app) as client:
        response = client.post("/v1/execute", json=packet.model_dump_json_dict())
    return packet, {
        "status_code": response.status_code,
        "text": response.text,
        "json": response.json(),
    }


def _only_record(captured: _Capture) -> logging.LogRecord:
    records = [r for r in captured.records if r.levelno == logging.WARNING]
    assert len(records) == 1, [r.getMessage() for r in captured.records]
    return records[0]


def test_a_refused_packet_logs_its_reason_on_the_node(captured: _Capture) -> None:
    reason = "Sync refused, nothing written: 1 defect(s): row 0 facility_id: expected string"
    packet, response = _execute(ValueError(reason))

    record = _only_record(captured)
    assert record.packet_id == str(packet.header.packet_id)  # type: ignore[attr-defined]
    assert record.action == "explode"  # type: ignore[attr-defined]
    assert record.error_class == "ValueError"  # type: ignore[attr-defined]
    assert record.problem_code is None  # type: ignore[attr-defined]
    assert record.reason == reason  # type: ignore[attr-defined]
    message = record.getMessage()
    for part in (str(packet.header.packet_id), "explode", "ValueError", reason):
        assert part in message, message
    assert response["json"]["payload"]["error"] == "ValueError"


def test_a_refused_packet_logs_its_correlation_id(captured: _Capture) -> None:
    """The id the caller put on the packet joins this line to the other services' logs."""
    packet, _response = _execute(ValueError("row 0 refused"), correlation_id="run-4711")

    assert packet.header.correlation_id == "run-4711"
    record = _only_record(captured)
    assert record.correlation_id == "run-4711"  # type: ignore[attr-defined]
    assert "correlation_id=run-4711" in record.getMessage()


def test_the_logged_correlation_id_is_redacted_and_bounded(captured: _Capture) -> None:
    """The id is caller-supplied text, so it follows the reason's redaction and length rules."""
    supplied = f"run-{SIGNING_KEY}-" + "x" * 20_000
    _execute(ValueError("row 0 refused"), correlation_id=supplied)

    record = _only_record(captured)
    logged = record.correlation_id  # type: ignore[attr-defined]
    assert logged == redact_reason(supplied, secrets=(SIGNING_KEY,))
    assert logged.startswith(f"run-{REDACTED}-")
    assert logged.endswith("[truncated]")
    assert SIGNING_KEY not in record.getMessage()


def test_the_caller_gets_only_the_class_name_by_default(captured: _Capture) -> None:
    reason = "internal detail the caller must not see"
    _packet, response = _execute(RuntimeError(reason))

    assert response["status_code"] == 200
    payload = response["json"]["payload"]
    assert payload["error"] == "RuntimeError"
    assert payload["message"] == "RuntimeError"
    assert reason not in response["text"]
    assert _only_record(captured).reason == reason  # type: ignore[attr-defined]


def test_the_problem_code_is_logged_and_the_caller_gets_only_the_problem(
    captured: _Capture,
) -> None:
    _packet, response = _execute(_Refused("row 7 carries an unmapped writer"))

    record = _only_record(captured)
    assert record.error_class == "_Refused"  # type: ignore[attr-defined]
    assert record.problem_code == "row_refused"  # type: ignore[attr-defined]
    assert record.reason == "row 7 carries an unmapped writer"  # type: ignore[attr-defined]
    payload = response["json"]["payload"]
    assert payload["error"] == "row_refused"
    assert payload["message"] == "the row was refused"
    assert "unmapped writer" not in response["text"]


def test_the_reason_is_logged_when_the_caller_also_receives_it(captured: _Capture) -> None:
    _packet, response = _execute(ValueError("exposed reason"), expose_internal_errors=True)

    assert response["json"]["payload"]["message"] == "exposed reason"
    assert _only_record(captured).reason == "exposed reason"  # type: ignore[attr-defined]


def test_the_reason_is_logged_when_no_failure_packet_is_returned(captured: _Capture) -> None:
    _packet, response = _execute(ValueError("no packet returned"), return_transport_errors=False)

    assert response["status_code"] >= 400
    assert _only_record(captured).reason == "no packet returned"  # type: ignore[attr-defined]


def test_the_logged_reason_redacts_the_node_s_own_secrets(
    captured: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATE_ADMIN_TOKEN", ADMIN_TOKEN)
    reason = f"signature mismatch for {SIGNING_KEY} vs {PEER_KEY} (admin {ADMIN_TOKEN}) on row 3"
    _execute(ValueError(reason))

    record = _only_record(captured)
    logged = record.getMessage() + " " + record.reason  # type: ignore[attr-defined]
    for secret in (SIGNING_KEY, PEER_KEY, ADMIN_TOKEN):
        assert secret not in logged
    assert record.reason == (  # type: ignore[attr-defined]
        f"signature mismatch for {REDACTED} vs {REDACTED} (admin {REDACTED}) on row 3"
    )


# Secret-shaped inputs are assembled at run time so this file never carries a
# literal that a secret scanner reads as a credential.
_PEM_BODY = "pem-body-" + "line-one"
_PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + _PEM_BODY + "\n-----END " + "PRIVATE KEY-----"
_URL_VALUE = "Zx9q" + "7run4"
_BEARER_VALUE = "tok" + "en.payload.sig9"
_ASSIGNED_VALUE = "Run4Neo" + "4jPw"
_API_VALUE = "k3y-value-" + "123456"


@pytest.mark.parametrize(
    ("text", "secret", "kept"),
    [
        (f"bad key {_PEM} end", _PEM_BODY, "bad key"),
        (
            "connect failed: postgresql+asyncpg://seam:" + _URL_VALUE + "@127.0.0.1:5432/seam",
            _URL_VALUE,
            "postgresql+asyncpg://seam:",
        ),
        ("upstream said Authorization: Bearer " + _BEARER_VALUE, _BEARER_VALUE, "Bearer"),
        ("config NEO4J_" + "PASSWORD=" + _ASSIGNED_VALUE + " rejected", _ASSIGNED_VALUE, "NEO4J_"),
        ("api" + '_key: "' + _API_VALUE + '"', _API_VALUE, "api"),
    ],
)
def test_secret_shaped_text_is_redacted(text: str, secret: str, kept: str) -> None:
    redacted = redact_reason(text, secrets=())
    assert secret not in redacted
    assert REDACTED in redacted
    assert kept in redacted


def test_redaction_leaves_ordinary_reasons_alone() -> None:
    reason = "row 0 facility_id: expected string (required id), got missing"
    assert redact_reason(reason, secrets=("absent-value", "")) == reason


def test_a_short_configured_secret_is_still_redacted() -> None:
    """Codex review on #97: a configured credential is redacted whatever its length."""
    short = "k" + "7q"
    assert redact_reason(f"refused under {short} at row 0", secrets=(short, "", "   ")) == (
        f"refused under {REDACTED} at row 0"
    )


def test_a_very_long_reason_is_bounded() -> None:
    redacted = redact_reason("x" * 20_000, secrets=())
    assert len(redacted) < 5_000
    assert redacted.endswith("[truncated]")


# Codex review on PR #96 (P1): quoted keys and whole quoted values.
_WORD_A = "hun" + "ter2" + "value"
_WORD_B = "abc" + "defgh"
_SPACED = "multi " + "word " + "value"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"pass' + 'word": "' + _WORD_A + '"}', _WORD_A),
        ("{'tok" + "en': '" + _WORD_B + "'}", _WORD_B),
        ("pass" + 'word="' + _SPACED + '" rejected', _SPACED),
        ("{'api" + "_key': '" + _WORD_B + "', 'row': 3}", _WORD_B),
    ],
)
def test_quoted_keys_and_whole_quoted_values_are_redacted(text: str, value: str) -> None:
    redacted = redact_reason(text, secrets=())
    # The whole quoted value, quotes included, becomes the marker; nothing else changes.
    expected = text.replace(f'"{value}"', REDACTED).replace(f"'{value}'", REDACTED)
    assert expected != text
    assert redacted == expected


def test_a_quoted_redaction_keeps_the_surrounding_structure() -> None:
    text = "{'row': 3, 'tok" + "en': '" + _WORD_B + "', 'field': 'name'}"
    assert redact_reason(text, secrets=()) == (
        "{'row': 3, 'tok" + "en': " + REDACTED + ", 'field': 'name'}"
    )


# Codex review on PR #96 (P2): an exception that cannot render itself.
class _Unrenderable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("cannot render")


def test_an_unrenderable_exception_still_returns_the_failure_packet(captured: _Capture) -> None:
    _packet, response = _execute(_Unrenderable())

    assert response["status_code"] == 200
    payload = response["json"]["payload"]
    assert payload["error"] == "_Unrenderable"
    assert payload["message"] == "_Unrenderable"
    record = _only_record(captured)
    assert record.error_class == "_Unrenderable"  # type: ignore[attr-defined]
    assert record.reason == "<unrenderable exception text>"  # type: ignore[attr-defined]


def test_each_key_block_is_redacted_alone_and_an_unterminated_one_to_the_end() -> None:
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    end = "-----END " + "PRIVATE KEY-----"
    two = f"x {begin}\nbody-one\n{end} mid {begin}\nbody-two\n{end} z"
    assert redact_reason(two, secrets=()) == f"x {REDACTED} mid {REDACTED} z"
    assert redact_reason(f"a {begin}\nbody-one no end", secrets=()) == f"a {REDACTED}"
