"""Log why the node refused a packet, on the node (lane SDK-ERRLOG-2).

A failure packet carries only the error class name, or the handler's declared
``problem`` code, unless ``L9_EXPOSE_INTERNAL_ERRORS`` is true
(``execution.create_error_transport_packet``). Before this module nothing
recorded the real reason anywhere, so an operator could not tell why a node
refused. The node now logs it at warning level: packet id, correlation id,
action, error class, the ``problem`` code when present, and ``str(exc)``. The
correlation id joins the line to the other services' logs; it is caller-supplied
text, so it is redacted and bounded exactly as the reason is.

The caller-facing packet is unchanged. Redaction applies to the logged text only.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping

from constellation_node_sdk.transport.packet import TransportPacket

from .config import NodeRuntimeConfig

_LOGGER = logging.getLogger(__name__)

REDACTED = "<redacted>"
MAX_REASON_LENGTH = 4_000
_TRUNCATED = " [truncated]"

# Secret-shaped text a reason can carry even when the value is not one of the
# node's own. Each pattern keeps its context and replaces only the value.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            # The block up to and including its END line, or to the end of the
            # text when the END line is missing.
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
            r"(?:(?!-----END [A-Z ]*PRIVATE KEY-----).)*"
            r"(?:-----END [A-Z ]*PRIVATE KEY-----)?",
            re.DOTALL,
        ),
        REDACTED,
    ),
    (
        re.compile(r"([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+@", re.IGNORECASE),
        r"\g<1>" + REDACTED + "@",
    ),
    (
        re.compile(r"\b(bearer|basic)(\s+)[a-z0-9._~+/=-]{8,}", re.IGNORECASE),
        r"\g<1>\g<2>" + REDACTED,
    ),
    (
        # A secret-named key, bare or quoted (``password=``, ``"token": ``,
        # ``'api_key':``), then its value: a whole quoted string, or a bare run.
        re.compile(
            r"(?i)((?<![a-z0-9_-])[\"']?[a-z0-9_-]*"
            r"(?:password|passwd|secret|token|api[_-]?key|private[_-]?key)"
            r"[a-z0-9_-]*[\"']?\s*[=:]\s*)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s'\",;}\]]+)"
        ),
        r"\g<1>" + REDACTED,
    ),
)
_UNRENDERABLE = "<unrenderable exception text>"


def _render(error: BaseException) -> str:
    """``str(error)``, or a fixed marker when the exception cannot render itself.

    An application exception whose ``__str__`` raises must not turn the node's
    failure handling into a second, unhandled error.
    """
    try:
        return str(error)
    except Exception:
        return _UNRENDERABLE


def node_secrets(
    config: NodeRuntimeConfig, environ: Mapping[str, str] | None = None
) -> tuple[str, ...]:
    """Every secret value this node holds: its signing material, its verifying
    keys (shared secrets under HMAC) and the Gate admin token it registers with."""
    env = os.environ if environ is None else environ
    values = [
        config.signing_key,
        config.signing_private_key,
        *config.verifying_keys.values(),
        env.get("GATE_ADMIN_TOKEN"),
        env.get("L9_SIGNING_SECRET"),
    ]
    return tuple(value for value in values if value)


def redact_reason(text: str, *, secrets: Iterable[str]) -> str:
    """``text`` with every known secret value and secret-shaped span replaced, bounded.

    A configured secret is redacted whatever its length: a short real credential
    must not be logged, and over-redacting a reason costs only readability.
    """
    redacted = text
    known = {value.strip() for value in secrets if value and value.strip()}
    for value in sorted(known, key=len, reverse=True):
        redacted = redacted.replace(value, REDACTED)
    for pattern, replacement in _PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    if len(redacted) > MAX_REASON_LENGTH:
        redacted = redacted[:MAX_REASON_LENGTH] + _TRUNCATED
    return redacted


def log_failure_reason(
    packet: TransportPacket,
    error: Exception,
    *,
    config: NodeRuntimeConfig,
    problem_code: str | None,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Log one refused packet's reason at warning level, secrets redacted.

    Never raises: the caller's failure handling continues whatever happens here.
    """
    try:
        secrets = node_secrets(config, environ)
        reason = redact_reason(_render(error), secrets=secrets)
        packet_id = str(packet.header.packet_id)
        correlation_id = packet.header.correlation_id
        if correlation_id is not None:
            correlation_id = redact_reason(correlation_id, secrets=secrets)
        action = packet.header.action
        error_class = error.__class__.__name__
        _LOGGER.warning(
            "node_failure_reason packet_id=%s correlation_id=%s action=%s error=%s "
            "problem=%s reason=%s",
            packet_id,
            correlation_id,
            action,
            error_class,
            problem_code,
            reason,
            extra={
                "packet_id": packet_id,
                "correlation_id": correlation_id,
                "action": action,
                "error_class": error_class,
                "problem_code": problem_code,
                "reason": reason,
            },
        )
    except Exception:
        _LOGGER.exception("node_failure_reason could not be logged")
