# Slice 2 findings (Claude Code 2.1.351, 2026-12-19)

Measurements and decisions behind `daemon.py` and `client.py`.

## Live latency through the auto-started daemon

Temporary `XDG_CACHE_HOME`, default profile, real Claude Code, Slack plugin `slack_read_user_profile`:

- Cold (spawn daemon, boot worker, discover, first call): 1.76 s.
- Warm, 10 calls: median 0.218 s, min 0.211 s, max 0.223 s.
- A new `Client` against the warm daemon (connect + hello + call): 0.213 s.
- 5 clients reading `slack_search_channels` at once with `coalesce_ttl=3`: 0.51 s, 1 upstream call (1 lead,
  4 joins).

## Decisions

- **Routing:** a key resolves in the default profile first; other profiles start only when the server is not
  connected there. That keeps one worker per machine in the common case and matches `default_profile` winning
  ambiguity. Explicit `profile=` pins one profile.
- **Pool key** includes the `claude` command and `--mcp-config` entries besides profile, chrome, cwd, built-ins and
  deny. Timeouts are not part of the key: the client that creates a pool sets them.
- **Burst** starts at most one booting worker at a time, and never counts boot time as "busy": waiters for the
  first worker never trigger bursts.
- **Negative cache** keys by (profile, cwd, server). Dead servers are denied in every later spawn for the TTL;
  the last diagnostic stays (also after the TTL) until a worker sees the server again or `refresh` runs, so a
  worker that denied the server never turns "needs login" into "unknown server".
- **Duplicate connectors:** after a profile's first discovery, connectors that duplicate an enabled plugin are
  added to the pool's deny list once and the worker restarts, so the plugin is offered. The pool's deny list
  only grows until `refresh`, so it never flip-flops.
- **Coalescing** keys by (pool, real server name, tool, canonical input). Only successful answers are cached;
  joiners of a failed leader get the same failure or error. Routing happens before any claim, so an error while
  routing can never leave joiners waiting.
- **Connection safety:** a client sends `hello` before any call, so the daemon counts the connection and an idle
  exit cannot swallow a call. A request that never left the client is resent; one that was sent and lost its
  connection raises `DaemonError` unless it is read-only (`hello`, `servers`, `tools`, `schema`, `status`).
- **Process hygiene:** the daemon is double-forked (never a zombie of the client), started with `python -P` from
  the cache folder, and its environment drops nested Claude Code variables and `CLAUDE_CONFIG_DIR`. The pid file
  holds an exclusive `flock` for the daemon's life; a socket file without a lock holder is stale and replaced.
  On shutdown the socket is unlinked and the lock released before workers close, so a new daemon can start at once.

## For Slice 3 / 4

- `OfferChanged` crosses the wire as its own class: surface it as retryable.
- `DaemonConnection.request(..., idempotent=True)` is safe to retry; calls are not.
- `python -m claude_mcp_call.daemon status|stop|refresh` exists; `cmcp daemon ...` can wrap `stop_daemon` and the
  `status` / `refresh` RPCs.
- `cmcp watch` should pass `coalesce_ttl` on read calls; one daemon serves every watcher.
