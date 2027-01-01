from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from constellation_node_sdk.gate.registration import NodeRegistration
from constellation_node_sdk.telemetry import (
    ExecutionSpan,
    execution_span,
    flush_telemetry,
    install_telemetry,
)
from constellation_node_sdk.transport.packet import TransportPacket

from .config import NodeRuntimeConfig, get_runtime_config
from .errors import raise_http_exception
from .execution import (
    create_error_transport_packet,
    execute_transport_packet,
    structured_problem_code,
)
from .failure_log import log_failure_reason
from .inbound_policy import validate_execute_ingress_packet, validate_relay_ingress_packet
from .lifecycle import LifecycleHook, NoOpLifecycle
from .observability import (
    RESULT_FAILED,
    RESULT_REJECTED,
    RESULT_RETURNED_ERROR_PACKET,
    ExecutionTimer,
    answer_result,
    configure_logging,
    metrics_response,
    record_execution,
    set_readiness,
)
from .participation import NodeParticipation, ParticipationStatus
from .preflight import run_preflight


def _key_material_from_config(config: NodeRuntimeConfig) -> tuple[bytes | str | None, str | None]:
    if config.signing_algorithm == "hmac-sha256":
        return config.signing_key, config.signing_algorithm
    if config.signing_algorithm == "ed25519":
        return config.signing_private_key, config.signing_algorithm
    return None, None


def _resolve_route_validation(
    *,
    route_mode: Literal["execute", "relay"],
    resolved_config: NodeRuntimeConfig,
) -> dict[str, Any]:
    if route_mode == "relay":
        return {
            "require_signature": resolved_config.relay_require_signature
            if resolved_config.relay_require_signature is not None
            else resolved_config.require_signature,
            "verify_hop_signatures": resolved_config.relay_verify_hop_signatures
            if resolved_config.relay_verify_hop_signatures is not None
            else resolved_config.verify_hop_signatures,
            "allowed_actions": (
                resolved_config.relay_allowed_actions or resolved_config.allowed_actions or None
            ),
            "allowed_packet_types": (
                resolved_config.relay_allowed_packet_types
                or resolved_config.allowed_packet_types
                or None
            ),
        }
    return {
        "require_signature": resolved_config.execute_require_signature
        if resolved_config.execute_require_signature is not None
        else resolved_config.require_signature,
        "verify_hop_signatures": resolved_config.execute_verify_hop_signatures
        if resolved_config.execute_verify_hop_signatures is not None
        else resolved_config.verify_hop_signatures,
        "allowed_actions": (
            resolved_config.execute_allowed_actions or resolved_config.allowed_actions or None
        ),
        "allowed_packet_types": (
            resolved_config.execute_allowed_packet_types
            or resolved_config.allowed_packet_types
            or None
        ),
    }


async def _handle_transport_request(
    request: Request,
    *,
    execution_mode: Literal["execute", "relay"],
    resolved_config: NodeRuntimeConfig,
    validate_ingress: Callable[[TransportPacket], None],
) -> JSONResponse:
    # The one span of an execution, at the same boundary as its metrics.
    with execution_span(
        execution_mode, node=resolved_config.node_name, headers=request.headers
    ) as span:
        return await _execute_transport_request(
            request,
            execution_mode=execution_mode,
            resolved_config=resolved_config,
            validate_ingress=validate_ingress,
            span=span,
        )


async def _execute_transport_request(
    request: Request,
    *,
    execution_mode: Literal["execute", "relay"],
    resolved_config: NodeRuntimeConfig,
    validate_ingress: Callable[[TransportPacket], None],
    span: ExecutionSpan,
) -> JSONResponse:
    packet: TransportPacket | None = None
    timer = ExecutionTimer()
    request_bytes: int | None = None
    try:
        raw = await request.body()
        request_bytes = len(raw) if raw else None
        body = json.loads(raw.decode("utf-8")) if raw else None
    except Exception as exc:
        span.result(RESULT_REJECTED)
        record_execution(
            config=resolved_config,
            result=RESULT_REJECTED,
            duration_seconds=timer.seconds(),
            request_bytes=request_bytes,
        )
        raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc

    try:
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        packet = TransportPacket.model_validate(body)
        if resolved_config.enforce_gate_only_ingress:
            validate_ingress(packet)
        # Named once it is a well-formed packet; identifiers only, never its payload.
        span.packet(packet)

        route_validation = _resolve_route_validation(
            route_mode=execution_mode,
            resolved_config=resolved_config,
        )

        response_signing_key, response_signing_algorithm = _key_material_from_config(
            resolved_config
        )

        response_packet = await execute_transport_packet(
            packet,
            node_name=resolved_config.node_name,
            signing_key=(
                response_signing_key if response_signing_algorithm == "hmac-sha256" else None
            ),
            signing_private_key=(
                str(response_signing_key)
                if response_signing_algorithm == "ed25519" and response_signing_key
                else None
            ),
            signing_key_id=resolved_config.signing_key_id,
            signing_algorithm=response_signing_algorithm,
            verifying_keys=resolved_config.verifying_keys,
            verifying_key_algorithms=resolved_config.verifying_key_algorithms,
            require_signature=route_validation["require_signature"],
            allowed_actions=route_validation["allowed_actions"],
            allowed_packet_types=route_validation["allowed_packet_types"],
            required_idempotency_actions=(resolved_config.require_idempotency_for_actions or None),
            replay_enabled=resolved_config.replay_enabled,
            dev_mode=resolved_config.dev_mode,
            verify_hop_signatures=route_validation["verify_hop_signatures"],
            allowed_clock_skew_seconds=resolved_config.allowed_clock_skew_seconds,
            max_packet_bytes=resolved_config.max_packet_bytes,
            max_hop_depth=resolved_config.max_hop_depth,
            max_delegation_depth=resolved_config.max_delegation_depth,
            max_attachments=resolved_config.max_attachments,
            max_attachment_size_bytes=resolved_config.max_attachment_size_bytes,
            allowed_attachment_schemes=resolved_config.attachment_allowed_schemes,
            allow_private_attachment_hosts=resolved_config.allow_private_attachment_hosts,
        )

        content = response_packet.model_dump_json_dict()
        status = str(response_packet.payload.get("status", "completed")).strip().lower()
        hop_len = len(packet.hop_trace) if packet.hop_trace is not None else 0
        response_bytes = len(
            json.dumps(content, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        hop = response_packet.hop_trace[-1] if response_packet.hop_trace else None
        result = answer_result(
            action=packet.header.action, status=status, code=hop.error_code if hop else None
        )
        span.result(result)
        span.answer(response_packet)
        record_execution(
            config=resolved_config,
            result=result,
            duration_seconds=timer.seconds(),
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            hop_count=hop_len,
            retry_count=packet.header.retry_count,
        )
        return JSONResponse(content=content)

    except Exception as exc:
        hop_len = (
            len(packet.hop_trace) if packet is not None and packet.hop_trace is not None else 0
        )
        span.failure(exc)
        if packet is not None:
            # The caller gets the class name or problem code (unless exposure is
            # on); the node keeps the reason, redacted (lane SDK-ERRLOG-2).
            log_failure_reason(
                packet,
                exc,
                config=resolved_config,
                problem_code=structured_problem_code(exc),
            )
        if packet is not None and resolved_config.return_transport_errors:
            response_signing_key, response_signing_algorithm = _key_material_from_config(
                resolved_config
            )
            failure_packet = create_error_transport_packet(
                packet,
                exc,
                node_name=resolved_config.node_name,
                signing_key=(
                    response_signing_key if response_signing_algorithm == "hmac-sha256" else None
                ),
                signing_private_key=(
                    str(response_signing_key)
                    if response_signing_algorithm == "ed25519" and response_signing_key
                    else None
                ),
                signing_key_id=resolved_config.signing_key_id,
                signing_algorithm=response_signing_algorithm,
                expose_internal_errors=resolved_config.expose_internal_errors,
            )
            content = failure_packet.model_dump_json_dict()
            response_bytes = len(
                json.dumps(content, separators=(",", ":"), sort_keys=True).encode("utf-8")
            )
            span.result(RESULT_RETURNED_ERROR_PACKET)
            span.answer(failure_packet)
            record_execution(
                config=resolved_config,
                result=RESULT_RETURNED_ERROR_PACKET,
                duration_seconds=timer.seconds(),
                request_bytes=request_bytes,
                response_bytes=response_bytes,
                hop_count=hop_len,
            )
            return JSONResponse(content=content)

        span.result(RESULT_FAILED)
        record_execution(
            config=resolved_config,
            result=RESULT_FAILED,
            duration_seconds=timer.seconds(),
            request_bytes=request_bytes,
            hop_count=hop_len,
        )
        raise_http_exception(exc)


def create_node_app(
    *,
    service_name: str | None = None,
    version: str | None = None,
    lifecycle_hook: LifecycleHook | None = None,
    config: NodeRuntimeConfig | None = None,
    auto_register_with_gate: bool = True,
    registration: NodeRegistration | None = None,
) -> FastAPI:
    """
    Build the canonical node runtime.

    With ``auto_register_with_gate`` (the default) and a Gate URL, the app owns
    the node's Gate participation (:class:`NodeParticipation`): it registers at
    startup, re-registers every ``GATE_REREGISTRATION_INTERVAL_SECONDS`` so the
    node recovers after Gate forgets it, and binds readiness to the outcome —
    ``GET /v1/ready`` answers 503 while Gate has not accepted the node.
    ``registration`` supplies the node identity in process; without it the
    ``GATE_NODE_SPEC_PATH`` spec file is used. ``GET /v1/health`` stays a
    liveness probe (always 200) and reports the participation status.

    ``auto_register_with_gate=False`` leaves registration to the caller and
    reports participation as ``disabled``.
    """
    resolved_config = config or get_runtime_config()
    resolved_service_name = service_name or resolved_config.service_name
    resolved_version = version or resolved_config.service_version
    resolved_lifecycle = lifecycle_hook or NoOpLifecycle()

    def _apply_readiness(app: FastAPI) -> None:
        participation: NodeParticipation = app.state.participation
        ready = bool(app.state.lifecycle_started) and participation.ready
        app.state.runtime_ready = ready
        set_readiness(config=resolved_config, ready=ready)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(resolved_config)
        run_preflight(resolved_config)
        install_telemetry(service_name=resolved_service_name)

        app.state.lifecycle_started = False
        _apply_readiness(app)

        await resolved_lifecycle.startup()
        app.state.lifecycle_started = True

        participation: NodeParticipation = app.state.participation
        await participation.start()
        _apply_readiness(app)

        try:
            yield
        finally:
            app.state.lifecycle_started = False
            _apply_readiness(app)
            await participation.stop()
            try:
                await resolved_lifecycle.shutdown()
            finally:
                await flush_telemetry()

    app = FastAPI(
        title=resolved_service_name,
        version=resolved_version,
        lifespan=lifespan,
        # The SDK owns the exporter of a node. FastAPI would add its own beside it, and every
        # span would arrive twice. FastAPI's spans for its own steps would hide the request's
        # span from the handler, so the execution's facts would land on one of those instead.
        # A FastAPI older than 0.162 keeps this as an unused extra.
        telemetry={"auto_configure": False, "operation_spans": False},
    )

    def _on_participation_change(_status: ParticipationStatus) -> None:
        _apply_readiness(app)

    if auto_register_with_gate and resolved_config.gate_url:
        app.state.participation = NodeParticipation.from_env(
            gate_url=resolved_config.gate_url,
            registration=registration,
            on_change=_on_participation_change,
            expected_node_name=resolved_config.node_name,
        )
    else:
        app.state.participation = NodeParticipation(gate_url=None, enabled=False)
    app.state.lifecycle_started = False
    app.state.runtime_ready = False

    def _participation_view() -> dict[str, Any]:
        participation: NodeParticipation = app.state.participation
        return participation.status.model_dump(mode="json")

    @app.get("/v1/health")
    async def health() -> dict[str, Any]:
        ready = bool(getattr(app.state, "runtime_ready", False))
        return {
            "status": "healthy" if ready else "starting",
            "service_name": resolved_config.service_name,
            "service_version": resolved_config.service_version,
            "node_name": resolved_config.node_name,
            "ready": ready,
            "gate_participation": _participation_view(),
        }

    @app.get("/v1/ready")
    async def ready_probe() -> JSONResponse:
        ready = bool(getattr(app.state, "runtime_ready", False))
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "ready": ready,
                "node_name": resolved_config.node_name,
                "gate_participation": _participation_view(),
            },
        )

    @app.get("/metrics")
    async def metrics() -> Response:
        return metrics_response()

    @app.post("/v1/execute")
    async def execute(request: Request) -> JSONResponse:
        def _validate_execute_ingress(packet: TransportPacket) -> None:
            validate_execute_ingress_packet(
                packet,
                local_node=resolved_config.node_name,
                gate_node_name=resolved_config.gate_node_name,
                require_route_kind=resolved_config.require_gate_mediation_provenance,
            )

        return await _handle_transport_request(
            request,
            execution_mode="execute",
            resolved_config=resolved_config,
            validate_ingress=_validate_execute_ingress,
        )

    if resolved_config.enable_relay_route:

        @app.post("/v1/relay")
        async def relay(request: Request) -> JSONResponse:
            def _validate_relay_ingress(packet: TransportPacket) -> None:
                validate_relay_ingress_packet(
                    packet,
                    local_node=resolved_config.node_name,
                    gate_node_name=resolved_config.gate_node_name,
                    require_route_kind=resolved_config.require_gate_mediation_provenance,
                    allowed_actions=(
                        resolved_config.relay_allowed_actions
                        or resolved_config.allowed_actions
                        or None
                    ),
                    allowed_packet_types=(
                        resolved_config.relay_allowed_packet_types
                        or resolved_config.allowed_packet_types
                        or None
                    ),
                )

            return await _handle_transport_request(
                request,
                execution_mode="relay",
                resolved_config=resolved_config,
                validate_ingress=_validate_relay_ingress,
            )

    return app
