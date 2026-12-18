# claude-mcp-call

Call tools of MCP servers, claude.ai connectors, MCP resources and Claude Code built-ins from scripts, through
Claude Code, with no model call and no tokens.

It uses the connections Claude Code already has: plugins, `claude mcp add` servers and claude.ai connectors with
their logins. It never reads Claude Code credentials; it only drives the `claude` CLI.

> v1.0 is in progress. This slice ships the engine (`Worker`), config, registry and `--verify`. The daemon,
> `Client`, CLI, MCP proxy and `watch` follow.

## Install

```sh
uv tool install git+https://github.com/Yarden-zamir/claude-mcp-call
```

Requires Python 3.15+ and [Claude Code](https://code.claude.com) on `PATH`, logged in. Zero Python dependencies.

## Use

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
