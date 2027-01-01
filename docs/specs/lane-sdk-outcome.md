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
| `accepted` | answered | accepted, completed, ok, success, cached, received, validated, processing, delegated, committed, claimed, renewed, released, found, and an answer without a word |
| `rejected` | the node refused what the caller asked | rejected, invalid_json, unauthorized, forbidden, conflict, refused |
| `not_found` | the record does not exist | not_found; `failed` with `OBJECT_NOT_FOUND` on `state.get` |
| `failed` | the node failed | failed, error |
| `returned_error_packet` | the handler raised | as before |
| `unknown` | a word this table does not have | any other |

Only `failed` and `returned_error_packet` mark a span as an error. The answer itself, its hops and its
signature are unchanged. An answer's own code stays on the span as `error.type`, also for `not_found`.

`conflict` and `refused` are no failures of the node: a write on a stale revision is refused because the node
works as designed, and the caller reads again. Every other `failed` answer stays a failure, whatever its code.

## For whoever reads the class

- A question for `failed` and `returned_error_packet` keeps its meaning and returns fewer, true failures.
- A node that says something bad in a word of its own was `failed` and is now `unknown`. Show `unknown` beside
  `failed`, or add the word to the table.
- Code that counts with `RESULT_ACCEPTED`, `RESULT_REJECTED` and `RESULT_FAILED` itself is not affected.

## Proof

`tests/runtime/test_outcome.py` sends each of these answers through a node and checks the counter and the span
together. Twelve of its cases fail on 1.4.1.
