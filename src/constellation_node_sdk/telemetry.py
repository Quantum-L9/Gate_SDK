"""Tracing for Gate and for every node: one implementation, configured by the deployment.

The deployment sets OpenTelemetry's standard variables on every release (l9-deploy ADR 0030).
With ``OTEL_EXPORTER_OTLP_ENDPOINT`` set and the ``telemetry`` extra installed, each execution
has one span and each packet sent has one. FastAPI 0.162 and later records the request's span
itself; the SDK then adds what only it knows, and opens no second span. Without the variable
or the extra, everything here does nothing.

A trace is observability only. It is never identity, authority, or part of a packet.
Telemetry never changes an execution: setup failures are logged, spans are exported by a
background thread through a bounded queue, and what cannot be delivered is dropped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal

from constellation_node_sdk.trace_context import (
    TraceContext,
    TraceContextError,
    parse_trace_context,
)

if TYPE_CHECKING:
    from constellation_node_sdk.transport.packet import TransportPacket

try:
    from opentelemetry import trace as _trace
    from opentelemetry.context import Context as _Context
except ImportError:  # the ``telemetry`` extra is not installed
    _trace = None  # type: ignore[assignment]

__all__ = [
    "ExecutionSpan",
    "execution_span",
    "flush_telemetry",
    "install_telemetry",
    "sending_span",
]

logger = logging.getLogger(__name__)

_INSTRUMENTATION = "constellation_node_sdk"
_ENDPOINT_VARIABLES = ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
_TIMEOUT_VARIABLES = ("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "OTEL_EXPORTER_OTLP_TIMEOUT")
_EXPORT_TIMEOUT_SECONDS = 2.0
_FLUSH_TIMEOUT_SECONDS = 5.0
_EXPORTER_LOGGERS = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.proto.http._common",
)
_FAILURE_LOG_INTERVAL_SECONDS = 300.0
#: An identifier that is safe to store as it is. Anything else is left out, not cleaned.
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_FAILED_RESULTS = frozenset({"failed", "returned_error_packet"})
_INSTALL_LOCK = threading.Lock()


class _FirstOfEachInterval(logging.Filter):
    """Let one record through per interval, so a stopped collector is visible, not deafening."""

    def __init__(self, interval_seconds: float) -> None:
        super().__init__()
        self._interval = interval_seconds
        self._next = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        now = time.monotonic()
        if now < self._next:
            return False
        self._next = now + self._interval
        return True


def install_telemetry(*, service_name: str) -> bool:
    """Start exporting spans when the deployment asks for it. Return whether spans are recorded.

    ``service_name`` is used only when the deployment names no service. A provider that the
    host application already installed is kept and used. This never raises.
    """
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    if not any(os.getenv(name, "").strip() for name in _ENDPOINT_VARIABLES):
        return False
    try:
        with _INSTALL_LOCK:
            return _install(service_name)
    except ImportError:
        logger.warning(
            "telemetry endpoint is set but constellation-node-sdk[telemetry] is not installed; "
            "no span is recorded"
        )
    except Exception:
        logger.exception("telemetry could not be started; the service runs without it")
    return False


def _install(service_name: str) -> bool:
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return True
    named = "service.name=" in os.getenv("OTEL_RESOURCE_ATTRIBUTES", "") or os.getenv(
        "OTEL_SERVICE_NAME"
    )
    resource = Resource.create({} if named else {"service.name": service_name})
    # The endpoint, headers, sampler, queue size and timeouts are OpenTelemetry's own variables.
    # Its default timeout is 10 seconds for each batch. At exit every queued batch waits for it,
    # which with no collector outlasts the time a deployment gives a service to stop.
    timeout = (
        None if any(os.getenv(name) for name in _TIMEOUT_VARIABLES) else _EXPORT_TIMEOUT_SECONDS
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=timeout)))
    trace.set_tracer_provider(provider)
    once = _FirstOfEachInterval(_FAILURE_LOG_INTERVAL_SECONDS)
    for name in _EXPORTER_LOGGERS:
        logging.getLogger(name).addFilter(once)
    logger.info("telemetry started for %s", resource.attributes.get("service.name"))
    return True


async def flush_telemetry() -> None:
    """Send what is still queued, within a bound. A stopping service calls this once.

    A server that ends on a signal runs no exit handler, so the last spans would be lost.
    """
    if _trace is None:
        return
    flush = getattr(_trace.get_tracer_provider(), "force_flush", None)
    if flush is None:
        return
    try:
        await asyncio.wait_for(
            asyncio.to_thread(flush, int(_FLUSH_TIMEOUT_SECONDS * 1000)), _FLUSH_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.warning("the last spans were not sent: %s", type(exc).__name__)


class ExecutionSpan:
    """What the runtime may say about one execution. Every method is safe when nothing records."""

    __slots__ = ("_name", "_span")

    def __init__(self, name: str = "", span: Any = None) -> None:
        self._name = name
        self._span = span

    @property
    def trace_context(self) -> TraceContext | None:
        """This span as a W3C carrier for the next hop, or ``None`` when nothing records."""
        if self._span is None:
            return None
        context = self._span.get_span_context()
        return TraceContext(
            f"00-{context.trace_id:032x}-{context.span_id:016x}-{int(context.trace_flags):02x}"
        )

    def packet(self, packet: TransportPacket) -> None:
        """Name the span for the packet's action and keep its identifiers, never its payload."""
        if self._span is None:
            return
        action = packet.header.action
        if self._set("l9.action", action):
            self._span.update_name(f"{self._name} {action}")
        self._set("l9.packet_id", str(packet.header.packet_id))
        self._set("l9.correlation_id", packet.header.correlation_id)

    def target(self, node: str) -> None:
        self._set("l9.target_node", node)

    def result(self, result: str) -> None:
        """Record the bounded result the metrics record for the same execution."""
        if self._set("l9.status", result) and result in _FAILED_RESULTS:
            self._error()

    def answer(self, packet: TransportPacket) -> None:
        """Name why a response failed, with the code its own hop already declares.

        A node that looks for a record and finds none answers ``failed`` too. Without the code
        that reads like an outage. ``_set`` leaves out a code that is not a plain identifier.
        """
        if packet.hop_trace:
            self._set("error.type", packet.hop_trace[-1].error_code)

    def http_status(self, status_code: int) -> None:
        if self._span is None:
            return
        self._span.set_attribute("http.response.status_code", status_code)
        if status_code >= 400:
            self._error()

    def failure(self, exc: BaseException) -> None:
        """The exception's class only. Its text can hold anything."""
        self._set("error.type", type(exc).__name__)
        self._error()

    def _set(self, key: str, value: object) -> bool:
        if self._span is None or not isinstance(value, str) or not _IDENTIFIER.match(value):
            return False
        self._span.set_attribute(key, value)
        return True

    def _error(self) -> None:
        if self._span is not None:
            self._span.set_status(_trace.StatusCode.ERROR)


_NOTHING = ExecutionSpan()


@contextmanager
def execution_span(
    name: str,
    *,
    node: str,
    headers: Mapping[str, str | Sequence[str]] | None = None,
    root: bool = False,
) -> Iterator[ExecutionSpan]:
    """Record one execution received by ``node``.

    A span the web framework already opened for this request becomes the execution's span.
    Otherwise one is opened, continuing the caller's W3C ``headers``. ``root=True`` starts a new
    trace whatever the caller sent, which is Gate's rule: a public client's trace headers are
    never continued.
    """
    if _trace is not None and not root:
        active = _trace.get_current_span()
        if active.is_recording():
            with _failing(ExecutionSpan(name, active)) as span:
                span._set("l9.node", node)
                yield span
            return
    carrier = None if root else _carrier(headers)
    with _recorded(name, kind="SERVER", carrier=carrier, root=root) as span:
        span._set("l9.node", node)
        yield span


@contextmanager
def sending_span(
    name: str, *, target_node: str, headers: Mapping[str, str] | None = None
) -> Iterator[tuple[ExecutionSpan, dict[str, str] | None]]:
    """Record one packet sent, and give back the headers to send with it.

    Trace headers are only ever continued, never added: where the caller passed a
    ``traceparent`` it is replaced by this span's own, in the same trace.
    """
    sent = dict(headers) if headers is not None else None
    carrier = _carrier(headers)
    with _recorded(name, kind="CLIENT", carrier=carrier) as span:
        span.target(target_node)
        context = span.trace_context
        if carrier is not None and context is not None and sent is not None:
            sent["traceparent"] = context.traceparent
        yield span, sent


def _carrier(headers: Mapping[str, str | Sequence[str]] | None) -> TraceContext | None:
    if not headers:
        return None
    wanted = {name: value for name, value in headers.items() if name.lower() in _TRACE_HEADER_NAMES}
    try:
        return parse_trace_context(wanted)
    except TraceContextError:
        return None


_TRACE_HEADER_NAMES = frozenset({"traceparent", "tracestate"})


@contextmanager
def _recorded(
    name: str,
    *,
    kind: Literal["SERVER", "CLIENT"],
    carrier: TraceContext | None,
    root: bool = False,
) -> Iterator[ExecutionSpan]:
    if _trace is None:
        yield _NOTHING
        return
    context: _Context | None = None
    if root:
        context = _Context()
    elif carrier is not None:
        context = _remote(carrier)
    with _trace.get_tracer(_INSTRUMENTATION).start_as_current_span(
        name,
        context=context,
        kind=_trace.SpanKind[kind],
        # Both would store the exception's text.
        record_exception=False,
        set_status_on_exception=False,
    ) as recorded:
        with _failing(
            ExecutionSpan(name, recorded) if recorded.is_recording() else _NOTHING
        ) as span:
            yield span


@contextmanager
def _failing(span: ExecutionSpan) -> Iterator[ExecutionSpan]:
    try:
        yield span
    except BaseException as exc:
        span.failure(exc)
        raise


def _remote(carrier: TraceContext) -> _Context:
    _version, trace_id, parent_id, flags = carrier.traceparent.split("-")
    parent = _trace.SpanContext(
        trace_id=int(trace_id, 16),
        span_id=int(parent_id, 16),
        is_remote=True,
        trace_flags=_trace.TraceFlags(int(flags, 16)),
    )
    return _trace.set_span_in_context(_trace.NonRecordingSpan(parent), _Context())
