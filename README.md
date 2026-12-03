# claude-mcp-call

Call tools of MCP servers and claude.ai connectors from scripts, through Claude Code, with no model call and no tokens.

It uses the connections that Claude Code already has: plugins, `claude mcp add` servers and claude.ai connectors with their logins.

## Install

```sh
uv tool install git+https://github.com/Yarden-zamir/claude-mcp-call
```

Requires Python 3.15+ and [Claude Code](https://code.claude.com) on `PATH`, logged in. Zero Python dependencies.

## Use

### Dynamic scripting in one live session (recommended for scripts)

`Session` starts Claude Code **once** (~2–4 s), connects all MCP servers, and lets your script run sequential or parallel tool calls (~0.3–0.9 s each) with no real LLM:

```python
from claude_mcp_call import Session

with Session(deny=["claude.ai Slack"]) as mcp:
    m365 = mcp.server("claude.ai Microsoft 365")
    slack = mcp.server("plugin:slack:slack")

    # Single dynamic calls (kwargs become the tool's JSON input)
    me = m365.get_me()
    channels = m365.teams_list_channels(teamId="<team id>")

    # Hyphenated tool names work via call syntax: m365("some-tool", ...)
    # Parallel batch in the same session:
    posts, history = mcp.call_many([
        m365.call("teams_list_channel_messages", teamId="<team id>", channelId="<ch id>", limit=25),
        slack.call("slack_read_channel", channel_id="C0123456789", limit=100),
    ])

    # Binary images are exposed on Answer.images (Answer is a str subclass)
    res = m365.read_resource(uri="file:///...")
    for img in res.images:
        print(img.media_type, len(img.data))
```

- `mcp.call_each(calls)` returns `ToolFailed` in place of failed calls and keeps the other answers.
- Large tool outputs (>50 KB) spilled by Claude Code to `<persisted-output>` are unwrapped automatically.
- Runs with `--tools ""` (no Bash/Read/Edit) and `--no-session-persistence` (no session files left on disk).

### One-shot CLI and functions

From the shell:

```sh
claude-mcp-call "claude.ai Microsoft 365" teams_list_channels '{"teamId": "<team id>"}'
claude-mcp-call plugin:slack:slack slack_read_channel '{"channel_id": "C0123456789", "limit": 10}'
```

From Python (`uv add git+https://github.com/Yarden-zamir/claude-mcp-call`):

```python
from claude_mcp_call import Call, call, call_each, call_many

channels = call("claude.ai Microsoft 365", "teams_list_channels", {"teamId": "<team id>"})
teams, slack = call_many([
    Call("claude.ai Microsoft 365", "teams_list_channels", {"teamId": "<team id>"}),
    Call("plugin:slack:slack", "slack_list_user_channels", {"limit": 200}),
])
```

`config_dir=` uses another Claude Code login folder (`CLAUDE_CONFIG_DIR`), with its own claude.ai connectors and MCP servers.

## Prove that no model runs

```sh
claude-mcp-call --verify
claude-mcp-call --verify "<server>" <tool> '<json input>'
```

1. A local trap server takes the model API. A normal prompt must send its model request there.
2. A one-shot hook session must send no model request.
3. A `Session` connects over its own local `127.0.0.1` fake `/v1/messages` server.

Run it again after each Claude Code update.

## How it works

- **One-shot (`call` / `call_many` / `call_each`):** runs each tool in an `mcp_tool` hook on `UserPromptSubmit` with a guard hook that exits 2, `ANTHROPIC_BASE_URL=http://127.0.0.1:9`, and asserts `num_turns == 0` and `total_cost_usd == 0`.
- **Live `Session`:** runs one `claude -p` process with `--tools ""`, `--no-session-persistence`, `"disableAllHooks": true`, and `ANTHROPIC_BASE_URL` pointing at an in-process `127.0.0.1` HTTP server that emits synthetic `tool_use` SSE responses driven by your Python script and reads `tool_result`s back. No model request ever leaves localhost.

## Limits

- Managed (enterprise) settings can override `ANTHROPIC_BASE_URL`. `--verify` detects this.
- One-shot hooks get only text (binary content gives `[resource]`); use `Session` for `Answer.images` and fast multi-step scripts.
- When a plugin and a claude.ai connector point at the same server, Claude Code suppresses the plugin. Turn off the connector with `--deny "<connector name>"` or `deny=[...]`.
