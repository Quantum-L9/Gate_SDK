# Lane SDK-ERRLOG-2 (QUEUED, not to be built until SDK releases un-hold): the SDK logs the failure reason on the node

- Decision: SDK-ERRLOG, option 2, queued for the next Gate_SDK release (owner via master, 2026-12-02).

## Outline
- In Gate_SDK `runtime/execution.py` `create_error_transport_packet` (or its caller in `runtime/app.py`), log the exception on the node, at warning level: packet id, action, error class, `str(exc)`, and the structured `problem` code when present.
- Keep returning only the class name (or the `problem` code) to the caller unless `L9_EXPOSE_INTERNAL_ERRORS` is true.
- Redact per-run secrets from the logged text.
- Tests cover: the log line on a refused packet; no message leak to the caller by default; redaction.
- Release: a Gate_SDK minor version, then relock Gate, EIE and CEG (`requirements.lock` and peers), which re-runs both rails.
- Owner: a Gate_SDK lane under the master's release GATE.
