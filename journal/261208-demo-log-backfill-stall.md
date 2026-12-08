# Demo log backfill stall after a restart

> Purpose: why the demo Loki logged `entry too far behind` for up to an hour after each deploy, and the fix.

## 1. What happened

The SRE agent reported `sre-demo-loki` rejecting writes with timestamps hours late. There was no clock problem.
Each time the fixture restarted (every server deploy, since it runs the same image), its pusher backfilled the
last six hours. Loki already held newer lines for those streams from the previous run, so it answered 400
`entry too far behind` for the oldest chunk. `push_range` raised on that, `run_pusher` kept `last` where it was,
and retried the same chunk every 15 s. No new demo lines were stored until Loki flushed the streams from memory,
30 to 60 minutes later. On 2026-12-08 that happened four times (00:00, 11:30, 14:00 and 16:00 UTC).

## 2. Fix

`push_range` treats a 400 that says `too far behind` or `too old` as done: Loki stores the rest of the request
and refuses only the old entries, which it already has. Any other error still raises and is retried. Raising
Loki's out-of-order window instead would have meant a longer `max_chunk_age` and more memory in a 256 MB
container, for lines the demo already holds.
