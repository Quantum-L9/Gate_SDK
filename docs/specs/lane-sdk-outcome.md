# Lane SDK-OUTCOME: a successful answer never counts as failed

Campaign: L9-CONSUMPTION-12-31

No release is part of this lane; it is meant for 1.4.2.

## The defect

The runtime counted an answer by the word in its own `status` field and called every word it did not know
`failed`, in `constellation_node_requests_total` and on the request's span. A node whose contract answers a
successful write with `committed`, or a successful claim with `claimed`, `renewed` or `released`, reported each
of them as a failure. The response hop was right all along.

## What counts as what

| Class | Meaning | Words |
|---|---|---|
| `accepted` | answered | accepted, completed, ok, success, cached, received, validated, processing, delegated, committed, claimed, renewed, released, found, healthy, synced, withdrawn, reinstated, version_advanced, and an answer without a word |
| `rejected` | the node refused what the caller asked | rejected, invalid_json, unauthorized, forbidden, conflict, refused, invalid_input, all_rejected |
| `not_found` | the record does not exist | not_found; `failed` with `OBJECT_NOT_FOUND` on `state.get` |
| `failed` | the node failed | failed, error, degraded, blocked, unhealthy, provider_unavailable, transport_unavailable, ledger_unavailable, not_acknowledged |
| `returned_error_packet` | the handler raised | as before |
| `unknown` | a word this table does not have | any other |

Only `failed` and `returned_error_packet` mark a span as an error. The answer itself, its hops and its
signature are unchanged. An answer's own code stays on the span as `error.type`, also for `not_found`.

`conflict` and `refused` are no failures of the node: a write on a stale revision is refused because the node
works as designed, and the caller reads again. Every other `failed` answer stays a failure, whatever its code.

## Where the words come from

A code search found every repository that starts a node with this SDK. In each of them, at its current main, every
registered handler was followed to the `status` of what it returns, constants and enumerations included. Each
word that means the node could not do the work is in the `failed` row. Words that only describe a report, or a
feature that is switched off, were left out on purpose: they are `unknown`.

## For whoever reads the class

- A question for `failed` and `returned_error_packet` keeps its meaning and returns fewer, true failures.
- A word that is not in the table was `failed` and is now `unknown`, also when it means trouble. Show it beside
  `failed`, or add the word to the table.
- Code that counts with `RESULT_ACCEPTED`, `RESULT_REJECTED` and `RESULT_FAILED` itself is not affected.

## Proof

`tests/runtime/test_outcome.py` sends each of these answers through a node and checks the counter and the span
together. On 1.4.1 every case fails whose word is no failure and was not in the table. The auditor's test is
there unchanged.
