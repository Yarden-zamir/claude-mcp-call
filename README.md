# claude-mcp-call

Call tools of MCP servers, claude.ai connectors, MCP resources and Claude Code built-ins from scripts, through
Claude Code, with no model call and no tokens.

It uses the connections Claude Code already has: plugins, `claude mcp add` servers and claude.ai connectors with
their logins. It never reads Claude Code credentials; it only drives the `claude` CLI.

> v1.0 is in progress. Shipped: the engine (`Worker`), config, registry, `--verify`, the shared daemon and
> `Client`. The CLI, MCP proxy and `watch` follow.

## Install

```sh
uv tool install git+https://github.com/Yarden-zamir/claude-mcp-call
```

Requires Python 3.15+ and [Claude Code](https://code.claude.com) on `PATH`, logged in. Zero Python dependencies.

## Use

```python
from claude_mcp_call import Client

with Client() as c:                                   # talks to the shared daemon; starts it on first use
    chat = c["chat"]                                  # alias, slug (`plugin:chat:chat` -> `chat`) or exact name
    print(chat.read_profile())                        # Answer: a str, with images on .images
    me, rooms = c.call_many([c["docs"].call("get_me"), chat.call("search_channels", query="general")])
    print(chat.schema("read_channel").input_schema)   # full JSON schema
    print(chat.resources(), chat.read_resource("file:///..."))
    for s in c.servers():
        print(s.slug, s.profile.name, s.status, s.diagnostic)
```

- Servers route by name across every Claude Code profile: the default profile answers when the server is
  connected there; otherwise the other profiles start and the one where it is connected answers. Pass
  `Client(profile="work")` (a name or a `CLAUDE_CONFIG_DIR` path) to pin one. Ambiguity and `needs-auth` raise
  with the exact fix. Profiles are told apart by folder, and a client without a profile only routes among the
  discovered and configured profiles (including a `default_profile` folder from the config), never to a folder
  another client pinned. A `default_profile` that does not resolve is an error. Slugs are computed per profile
  (`servers()` lists each profile's own), so which server a slug means never depends on which profiles are running.
- `call_many` / `call_each` run their calls in parallel in one turn. Separate calls (other threads, processes or
  clients) never wait for each other's turn: a slow call never delays a fast one.
- `coalesce_ttl=3` (per client, or per call: `srv.run(tool, coalesce_ttl=3, **input)`) lets identical calls share
  one upstream call while it runs and reuse its answer for 3 s. Use it for reads only.
- `Client(daemon=False)` runs its own workers in this process instead, closed with the client.
- Module-level `call`, `call_many` and `call_each` use a shared daemon client.
- A tool name that clashes with a `Server` method (`call`, `run`, `schema`, `tools`, `resources`,
  `read_resource`) is reachable as `srv["schema"](...)`.

### The daemon

The first `Client` starts a detached daemon on a Unix socket at `$XDG_CACHE_HOME/claude-mcp-call/daemon.sock`
(`~/.cache/...` by default; folder `0700`, socket and pid file `0600`), speaking newline-delimited JSON-RPC 2.0.
A socket left by a crashed daemon is replaced; a client whose daemon crashed reconnects to a new one (a call that
was in flight raises `DaemonError`, because it may have run).

- Workers are pooled per profile and mode (`chrome`, `cwd`, `builtin_tools`, `deny`, `mcp_config`). Each pool
  keeps one warm worker. When every worker of a pool stayed busy for 0.5 s, it starts another, up to 3. Extra
  workers exit after 90 s idle, the last one after 5 min; the daemon exits after 10 min with no worker and no
  connection. A pool's worker timeouts come from the client that created it.
- Servers a worker reports `failed` or `needs-auth` are denied for 15 min in workers of the same profile and mode
  started later, so they boot without waiting on dead endpoints; calls to them keep failing with the login or
  inspect command. After those 15 min, the next call to such a server checks it again on a new worker.
- If any worker reports a possible real model call (`ModelWasCalled`), its pool refuses all work until `refresh`.
- After `claude mcp login` or adding a server, run `refresh` (`Client.refresh()`, or
  `python -m claude_mcp_call.daemon refresh`): it starts a new generation of caches, discovery and workers. Calls
  still running finish on the old workers and answer only their own callers.
- `Client(socket_path=...)` may name another socket (relative paths are taken from the current folder). An existing
  folder there is never changed: it must belong to you and be writable only by you. That daemon's pid, log and start
  lock live in `$XDG_CACHE_HOME/claude-mcp-call/sockets/<hash of the socket path>/`, never next to the socket.
- `python -m claude_mcp_call.daemon status|stop|refresh` inspects or controls it (`stop` waits until the daemon
  is confirmed gone). It runs with the environment
  of the process that started it, minus nested Claude Code session variables and `CLAUDE_CONFIG_DIR`.
- Only your user can reach the socket. Any client on it can start workers with any `claude` command, as you.

### Low level: `Worker`

```python
from claude_mcp_call import Call, Worker

with Worker() as w:                                   # one warm `claude -p` process, ~2-4 s to boot
    print(w.call("plugin:slack:slack", "slack_read_user_profile"))
    me, chans = w.call_many([
        Call("claude.ai Microsoft 365", "get_me", {}),
        Call("plugin:slack:slack", "slack_search_channels", {"query": "general"}),
    ])                                                # parallel, in one turn
    print(w.schema("claude.ai Microsoft 365", "get_me").input_schema)
    print(w.list_resources())                         # ListMcpResourcesTool
    for s in w.servers():
        print(s.name, s.status)                       # connected / needs-auth / failed / pending
```

- `Worker(config_dir="~/.claude-work")` uses another Claude Code login. Without it, an inherited
  `CLAUDE_CONFIG_DIR` is removed, so a parent session never picks the profile.
- `Worker(cwd=...)` also loads that project's settings and `.mcp.json`. `chrome=True` adds Claude in Chrome.
- `Worker(builtin_tools=["WebFetch"])` enables built-ins; WebFetch returns the page markdown at $0.
- `call_each` returns `ToolFailed` in place of failed calls; its `reason` says how to fix it (for example the
  exact `claude mcp login` command).
- Images come back on `Answer.images`. Outputs that Claude Code spills to a file (`<persisted-output>` for
  built-ins, `Error: result (...) exceeds maximum allowed tokens. Output has been saved to ...` for MCP tools) are
  read back in full and unchanged, and lossless originals replace inline images, but only when the worker can prove
  the file is its own: a worker without `cwd` runs in a private folder, so its spill folder is unique.
  **With `cwd`** (a project folder other Claude Code sessions share) the worker cannot tell whose file it is, so
  you get the original notice (with the file path) and the inline image instead.
- When two servers' names overlap (`echo` and `echo__extra`), a call runs only on the server that Claude Code's
  tool lists say owns the tool name. If ownership is unclear, or the offer changes while the lists do not, the call
  fails and nothing runs.
- History stays small: after 20 turns (any kind) or 50 KB of encoded payload the worker sends `/clear` (about
  0.01 s, MCP servers stay connected).
- Every turn must reach the local fake model, report `served_by_anthropic: false` and cost exactly $0. Otherwise
  the worker raises `ModelWasCalled` and refuses further calls (state BROKEN), as it does for a failed turn or a
  missing `tool_result`. Ordinary tool errors come back as `ToolFailed` and the worker stays usable.

Optional config: `~/.config/claude-mcp-call/config.json` (`profiles`, `default_profile`, `aliases`, `deny`,
`read_only`, `watches`, with `${ENV_VAR}` expansion). Profiles are discovered from `~/.claude`, `~/.claude-*`
and `$CLAUDE_CONFIG_DIR`.

## Prove that no model runs

```sh
claude-mcp-call --verify
claude-mcp-call --verify "<server>" <tool> '<json input>' [--profile ~/.claude-work]
```

1. A local trap server takes the model API. A normal prompt must send its model request there.
2. A `Worker` started from an environment that points at the trap and looks like a nested Claude Code session
   must send 0 requests to the trap, report `served_by_anthropic: false` and cost $0.
3. `/clear` must reset `messages[]` to its baseline without disconnecting any MCP server.
4. With a server and tool, that tool must answer (and `ListMcpResourcesTool` too), with latencies.

Run it again after each Claude Code update.

## How it works

One `claude -p --input-format stream-json --output-format stream-json` process per worker, with
`ANTHROPIC_BASE_URL` pointing at an in-process `127.0.0.1` fake `/v1/messages` server. Each turn is a user
message with a per-process random sentinel; the fake server answers with synthetic `tool_use` blocks, Claude Code
runs the tools and sends the `tool_result`s back, and the fake server ends the turn. Nothing in the package makes
an outbound HTTP request.

## Limits

- Managed (enterprise) settings can override `ANTHROPIC_BASE_URL`. `--verify` detects this.
- When a plugin and a claude.ai connector point at the same server, Claude Code suppresses the plugin. Turn off
  the connector with `deny=[...]`; `Registry.denies()` computes it from enabled plugins.
