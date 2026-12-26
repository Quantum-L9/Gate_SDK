
Node Runtime — Execution Contract

Overview

A node is a pure execution unit.

It:
	•	receives TransportPacket
	•	executes action
	•	returns TransportPacket

It does NOT:
	•	route
	•	discover peers
	•	call other nodes directly

⸻

Core Rule

All outbound work MUST go through Gate


⸻

Execution Flow

Gate → Node
Node validates packet
Node executes action handler
Node returns response packet


⸻

Handler Contract

async def handler(packet: TransportPacket) -> TransportPacket:
    ...


⸻

Responsibilities

1. Deterministic Execution

Same input → same output (ideally)

2. No Side Routing

No:

node → node direct calls


⸻

3. Response Integrity

Must return valid TransportPacket.

⸻

Concurrency Model

Node:
	•	is async
	•	should be stateless where possible
	•	must respect concurrency limits

⸻

Delegation Pattern

If node needs another action:

node → gate → node

Never:

node → node


⸻

Anti-Patterns

❌ Embedded Routing Logic

Node deciding where to send work

❌ Shared Mutable State

Breaks reproducibility

⸻

Design Insight

Node = pure function + side effects

Gate = control plane

⸻

## Telemetry

A node writes no telemetry code. `create_node_app` serves the bounded metrics on `GET /metrics`, and
records traces when both of these hold:

1. the node depends on `constellation-node-sdk[telemetry]`;
2. the deployment sets `OTEL_EXPORTER_OTLP_ENDPOINT`. l9-deploy sets it on every release, with the
   service's name, version, environment and commit (l9-deploy ADR 0030).

| Span | Recorded by | Attributes |
|---|---|---|
| the request's own span, else `execute <action>` or `relay <action>` | the node that received the packet. FastAPI 0.162 and later opens it; the SDK adds the attributes | `l9.node`, `l9.action`, `l9.packet_id`, `l9.correlation_id`, `l9.status`, `error.type` |
| `send` | whoever sent it: Gate to a worker, or a node to Gate | `l9.target_node`, `http.response.status_code`, `error.type` |

`error.type` is the code that the response's hop declares (a handler's own `code`, its `problem` code, or the
exception's class), so `OBJECT_NOT_FOUND` does not read like an outage.

Gate starts a new trace for each public request and never continues the caller's. So a node's own call to
Gate, and what Gate then dispatches, are two traces with the same `l9.correlation_id`.

A product that measures something of its own uses `opentelemetry.trace.get_tracer(...)` as usual. Its spans
join the execution's. It must not create a provider or an exporter. If the host application did install a
provider, the SDK uses that one.

OpenTelemetry's own variables apply (`OTEL_TRACES_SAMPLER`, `OTEL_SDK_DISABLED`, `OTEL_BSP_*`,
`OTEL_EXPORTER_OTLP_TIMEOUT`). The transport is OTLP over HTTP.
