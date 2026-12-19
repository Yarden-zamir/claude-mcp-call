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
- **Negative cache** keys by pool (resolved profile folder and the full mode: chrome, cwd, built-ins, deny, MCP
  configs and `claude` command) and server name. Dead servers are denied in every later spawn of that pool for
  the TTL; the last diagnostic stays (also after the TTL) until a worker sees the server again or `refresh` runs,
  so a worker that denied the server never turns "needs login" into "unknown server".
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

## Review round 1 changes

- Discovery is published per resolved profile folder and mode as immutable snapshots; every lookup builds a
  private `Registry`, so readers never see a table mid-update and two folders both named `.claude` stay apart.
  An unpinned client routes only among discovered and configured profiles.
- `ModelWasCalled` from any worker of a pool (boot, burst boot, call, discovery) poisons that pool until refresh,
  and always propagates, also from a non-default profile during listing or routing.
- `refresh` starts a new generation: new pools, snapshots, coalescer and negative cache. Old work settles its own
  waiters and cannot write into the new generation.
- The negative cache is keyed by pool (profile folder and full mode). An expired entry makes the next call to that
  server re-discover on a newly started worker before the call is rejected.
- Specs are published again whenever a worker's offer or server view changes after a call (measured cost: under
  1 ms when unchanged). Warm outliers of 0.3–0.9 s seen in live runs come from the upstream call, not publishing.
- Socket paths are made absolute up front; only the application's own cache folder is chmodded, any other existing
  folder is validated only. Requests are serialized before a future is registered.
- `servers()` returns entries with tool specs in both modes.

## Review round 2 changes

- Unpinned routing and listing include the configured `default_profile` even when it is a folder outside the
  discovered ones (under a unique name when its name clashes). A configured default that does not resolve is an
  error, never a fallback to another profile.
- A poisoned pool is checked before discovery snapshots, cached answers and in-flight joins are served; `status`
  and `refresh` still work. Every raise builds a new `ModelWasCalled` from the stored evidence.
- Each worker keeps its own specs; a publication is always one worker's servers with that worker's specs.
- A dead report starts a deny period only when it is new, or comes from a worker started after the period ended
  (a recheck). Routine calls on older workers no longer extend it.
- When a recheck finds a server back on a new worker, every older worker of the pool is outdated (idle ones close
  now, busy ones on release) and their late reports are dropped.
- A server still connecting (`pending`) gets another bounded chance on a worker (`Worker.settle`: one local turn,
  then the usual settling) before the route is rejected.
- Daemon starts are serialized by a `daemon.sock.start` lock: the socket is checked again under it, and the
  launcher waits until the new daemon listens (or finds another one) before the lock is released, so no stray
  daemon starts later. `stop_daemon` returns True only when the socket, the lock and the process are all gone,
  and raises `DaemonError` when that cannot be confirmed.
- Concurrent creation of a custom socket folder is allowed; the resulting folder is checked.
- A closed hub creates no pool, so no worker can start after `close()`.

## Review round 3 changes

- Keys resolve in one profile's own view: the default profile first, then the others, where the key must be usable
  in exactly one. `servers()` lists each profile's own slugs, so a slug never changes meaning when another client
  starts more profiles.
- A custom socket's pid, log and start lock live under `sockets/<sha256 of the socket path>/` in the cache folder.
  `shutdown` replies with the daemon's pid and pid file, which `stop_daemon` uses to confirm.
- The negative cache remembers when a failure was first seen. A live report from a worker started after that is a
  recovery, on any publication: older workers are outdated and their reports dropped. A live report from an older
  worker changes nothing.
- Retiring busy or booting workers still count toward `max_workers`.
- Boot threads are tracked: a boot not yet started is cancelled at close, one in progress is drained, so
  `Pool.close` returns only when no worker can still start. Worker construction is inside the failure path, and a
  boot thread that cannot start rolls its slot back.
- Launch failures (`claude` missing) are `WorkerError`s; discovery threads propagate unexpected failures after
  joining, and when no profile at all could start, the startup error is raised instead of "unknown server".
- An invalid config raises a new `ConfigError` on every access.

## For Slice 3 / 4

- `OfferChanged` crosses the wire as its own class: surface it as retryable.
- `DaemonConnection.request(..., idempotent=True)` is safe to retry; calls are not.
- `python -m claude_mcp_call.daemon status|stop|refresh` exists; `cmcp daemon ...` can wrap `stop_daemon` and the
  `status` / `refresh` RPCs.
- `cmcp watch` should pass `coalesce_ttl` on read calls; one daemon serves every watcher.
