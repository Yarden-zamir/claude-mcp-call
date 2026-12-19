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

- **Classifier** (`policy.py`) follows design section 8 literally: config deny, config allow, write words,
  read words, fail closed. Names split into words (`_ - . /`, camelCase) and vocabulary matches whole words or word
  sequences anywhere in the name, because MCP tools carry a vendor prefix (`<vendor>_read_channel`). `resolve` is
  both a write word and a read prefix in the design; the write rule runs first, so `resolve_*` is blocked unless
  `read_only.allow` lists it. Config deny beats config allow. Globs match `tool` or `<server>/<tool>` (key or full
  name).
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
