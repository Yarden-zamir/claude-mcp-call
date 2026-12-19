# Slice 3 findings (Claude Code 2.1.351, 2026-12-19)

Decisions and measurements behind `cli.py`, `proxy.py`, `policy.py`, `schema.py` and `stubs.py`.

## Live measurements

Temporary `XDG_CACHE_HOME` (own daemon), default profile, real Claude Code, Slack plugin:

- `cmcp mcp --only slack --read-only` over stdio: `initialize` + `tools/list` 1.59 s cold (daemon start, worker
  boot, discovery); 15 of 30 Slack tools listed, every write tool absent; `slack_read_user_profile` 0.43 s.
- `cmcp ls` cold 2.74 s (both profiles); `cmcp doctor` warm 0.16 s; `cmcp --read-only slack slack_search_channels`
  warm 0.59 s.
- `ListMcpResourcesTool` answers the sentence "No resources found. ..." when there are none; the proxy and
  `cmcp resources --json` turn that into an empty list.

## Decisions

- **Classifier** (`policy.py`) follows design section 8: config deny, config allow, write words anywhere, a read
  prefix leading the name (after the server's own prefix) or an exact read-only name, otherwise fail closed. See
  review round 1 below. `resolve` is both a write word and a read prefix in the design; the write rule runs first,
  so `resolve_*` is blocked unless `read_only.allow` lists it. Config deny beats config allow. Globs match `tool`
  or `<server>/<tool>` (key or full name).
- **Proxy naming:** one source is unprefixed; with several (built-ins count as the source `builtin`) every tool is
  `<key>__<tool>`, the key sanitized to `[A-Za-z0-9_-]`. A name clash is logged and the later tool skipped.
  Without `--only`, every connected server is offered by slug (deduplicated across profiles; routing picks the
  default profile as in Slice 2).
- **Proxy errors:** an unknown or read-only-blocked tool is a JSON-RPC `-32602`; a tool, routing, worker or daemon
  failure is a result with `isError: true`, so the agent reads the reason (login command and so on). One server that
  cannot answer is logged on stderr and left out; the others are still served.
- **`OfferChanged`** is retried once by the CLI and the proxy (nothing ran). `batch` reports it per line.
- **Streamable HTTP:** POST answers `application/json` (no SSE stream; GET is 405). Sessions come from `initialize`
  (`Mcp-Session-Id`, at most 1024 kept); `Host` and `Origin` must be loopback (DNS rebinding); `--token` /
  `$CMCP_MCP_TOKEN` adds a bearer check. Binding refuses anything but loopback before any worker starts.
- **CLI parsing:** global options are pulled out of the whole line first (`parse_known_args`), then the first word
  picks a registered command or a direct call `<server> <tool>`. `key=value` over a JSON object overrides its key;
  repeating an array key appends; `=@missing-file` is an error that suggests `\@` (a silent literal would send the
  wrong text).
- **Closed enums** are checked before the call; strings are never JSON-parsed (`text=10` stays `"10"`).
- `claude-mcp-call` and `cmcp` both point at `claude_mcp_call.cli:main`; `python -m claude_mcp_call` runs it too.
  `--verify` accepts a slug for the probe server.

## For Slice 4 (`watch`)

- Register the command from `watch.py` (or in `cli.py`) with `@command("watch", help, configure)`; the handler gets
  a `Context` (`ctx.client()`, `ctx.policy()`, `ctx.config()`, `ctx.print/note/emit_json`, `ctx.args` with every
  global option) and an argparse namespace, and returns the exit code.
- `parse_tool_args(tokens, schema, stdin)` gives ad-hoc watches the same `k=v` coercion as direct calls.
- `ReadOnlyPolicy` can gate watch polls; `Proxy` and the CLI already share it.
- The per-call timeout is the global `--call-timeout`, so `--timeout 2h` stays free for `cmcp watch` as the design
  uses it. Global options are parsed out of the whole line before the command, so a watch flag must not reuse a
  global name (`--json`, `--read-only`, `--profile`, ... are already global and visible in `ctx.args`).

## Review round 1 changes

- **Classifier:** a read word must lead the name (after an optional prefix naming the tool's own server, taken from
  the key and the full server name), or the whole name must be a read-only name. `mark_as_read`, `change_status`
  and `clear_list` fail closed. Live Slack still offers the same 15 read tools, because `slack_` is the server's
  own prefix.
- **Bound dispatch:** `Client.resolve(key)` (daemon method `resolve`) returns the entry a key routes to now, and
  `call_each(..., exact=True)` (also `call`/`call_many`) accepts only exact server names, for the server and for the
  resource tools' `server` input. The proxy and the CLI check the policy on (canonical tool, key, full name) and
  dispatch to that exact name, so a refreshed alias or slug cannot reroute an authorized call; the next
  `tools/list` re-resolves and re-checks. `OfferChanged` retries go to the same exact server. The daemon protocol is
  now 2, so a client restarts an older daemon that would ignore `exact`.
- **Batch** rows resolve their spec like a direct call; **resources** (CLI and proxy) and the **`--verify`** probe
  and its resource listing run the policy first.
- **Proxy input:** only a missing `params` or `arguments` defaults to `{}`; any other non-object is -32602 before
  dispatch. An explicit empty `--only` is refused.
- **HTTP:** exact loopback allowlist for bind, `Host` and `Origin` (`null` and malformed origins are 403), sessions
  remember their negotiated version, and `MCP-Protocol-Version` must be supported and match.
- `CMCP_MCP_TOKEN` is dropped from the daemon's and every worker's environment (`engine.PRIVATE_VARS`).
- `emit-pyi` writes docstrings as `repr` literals; `doctor` runs `claude --version` with the daemon's scrubbed
  environment and fails the check on a non-zero exit or a timeout.

## Review round 2 changes

- **Profiles:** `Call` has an optional `profile` (name or folder). A resolved call carries its entry's profile folder
  through dispatch, resource calls and retries (CLI, batch and proxy), and `Hub._route` resolves it in that profile
  only. A key that resolves in `work` to a server name the default profile also has now runs in `work`. The
  daemon protocol is now 3 (per-call `profile` on the wire).
- **Unscoped resource tools:** in read-only mode `ListMcpResourcesTool` / `ReadMcpResourceTool` need a `server`
  input (builtin and batch), because an unscoped listing would reach servers the policy denies. `cmcp --read-only
  resources` already lists server by server.
- **`--verify`:** a probe must name an MCP server (built-in and resource probes are refused before startup). The
  profile comes from `--profile`, else `default_profile`, else `~/.claude`, like a client's default. `deny` merges the
  config's `deny` with `--deny`, and applies to the trap prompt's `--settings` too. A probe of a denied server (or of
  an alias whose target is denied) fails before startup. The policy runs on the resolved server and canonical tool,
  before dispatch, so aliases and `<server>/<tool>` allow globs count.
- **Batch retries:** only rows retried after `OfferChanged` take the retry's outcome or failure; finished rows keep
  their answers.
- **HTTP:** `Host` must be exactly a loopback authority (`127.0.0.1`, `localhost` or `[::1]`, optional port 1-65535)
  and `Origin` exactly `http(s)://<that>[:port]`: user info, paths, queries, fragments and suffixes are 403. `DELETE`
  shares the session and `MCP-Protocol-Version` checks, so a bad header is 400 and the session stays. `close()`
  shuts down every accepted keep-alive connection, and requests that arrive while closing get 503.

## Review round 3 changes

- **`--verify` probe resolution** uses `Registry.resolve`: an alias whose target is missing, or an unknown or
  unconnected server, fails verification before any resource listing or probe; a missing tool fails too. It never
  falls back to a server whose name equals the key.
- **Profile discovery** in `--verify` and `doctor` uses `daemon.discovery_env()` (no inherited
  `CLAUDE_CONFIG_DIR`), as the hub does; `--profile <path>` still works.
- **Per-call profiles** are normalized with `daemon.normalize_profile` (the helper behind `Options.make`) before
  they cross the wire, so `Call(..., profile="./p")` means the caller's folder in daemon mode too.
- **Resource tools** use their known spec (`cli.RESOURCE_SPECS`) instead of a built-in lookup on the default
  profile, so scoped `resources`, `resource` and `--read-only resources` work with only `~/.claude-work`. `help`
  asks the live spec first.
- **Group failures:** `Hub.call_each` keeps finished groups. When some calls of a request finished (or were refused
  while routing), a failing group's calls become `ToolFailed("<Error>: ...")`; a request where nothing finished
  still raises, and `ModelWasCalled` (and interrupts) always raise.
- **Image saving** never hides results: `save_images` returns the local error, the row or envelope stays `ok` with
  `save_error` and inline image data, and the exit code is 4 ("ran; do not repeat").
- **HTTP:** every early rejection (path, shutdown, Host, Origin, token, bad length) replies `Connection: close` and
  closes, because the body was never read.
- `emit-pyi` leaves tools named like `Server` attributes (`tools`, `schema`, `call`, ...) or starting with `_` out
  of the methods (reach them as `srv["tools"](...)`); help and stubs render union members one by one
  (`Literal['asc', 'desc'] | None`).
