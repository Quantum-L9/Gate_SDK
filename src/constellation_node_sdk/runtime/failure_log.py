"""Log why the node refused a packet, on the node (lane SDK-ERRLOG-2).

A failure packet carries only the error class name, or the handler's declared
``problem`` code, unless ``L9_EXPOSE_INTERNAL_ERRORS`` is true
(``execution.create_error_transport_packet``). Before this module nothing
recorded the real reason anywhere, so an operator could not tell why a node
refused. The node now logs it at warning level: packet id, action, error class,
the ``problem`` code when present, and ``str(exc)`` with secrets redacted.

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
# A configured value shorter than this is not treated as a secret: replacing it
# would redact ordinary words in the reason.
MIN_SECRET_LENGTH = 8
MAX_REASON_LENGTH = 4_000
_TRUNCATED = " [truncated]"

# Secret-shaped text a reason can carry even when the value is not one of the
# node's own. Each pattern keeps its context and replaces only the value.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        REDACTED,
    ),
    (
        re.compile(r"([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+@", re.IGNORECASE),
        r"\g<1>" + REDACTED + "@",
    ),
    (
        re.compile(r"\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        r"\g<1>\g<2>" + REDACTED,
    ),
    (
        re.compile(
            r"(?i)\b([a-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key)"
            r"[a-z0-9_-]*\s*[=:]\s*)(['\"]?)[^\s'\",;]+"
        ),
        r"\g<1>\g<2>" + REDACTED,
    ),
)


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
    """``text`` with every known secret value and secret-shaped span replaced, bounded."""
    redacted = text
    for value in sorted({s.strip() for s in secrets if s}, key=len, reverse=True):
        if len(value) >= MIN_SECRET_LENGTH:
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
    """Log one refused packet's reason at warning level, secrets redacted."""
    reason = redact_reason(str(error), secrets=node_secrets(config, environ))
    packet_id = str(packet.header.packet_id)
    action = packet.header.action
    error_class = error.__class__.__name__
    _LOGGER.warning(
        "node_failure_reason packet_id=%s action=%s error=%s problem=%s reason=%s",
        packet_id,
        action,
        error_class,
        problem_code,
        reason,
        extra={
            "packet_id": packet_id,
            "action": action,
            "error_class": error_class,
            "problem_code": problem_code,
            "reason": reason,
        },
    )
