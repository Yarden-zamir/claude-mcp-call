# Slice 1 findings (Claude Code 2.1.351, 2026-12-17)

Live observations that shaped `engine.py`. Re-check them after each Claude Code update with `claude-mcp-call --verify`.

## stream-json protocol

- `system:init` is emitted again on **every** turn (and after `/clear`), with the current `mcp_servers[].status`
  and `served_by_anthropic` (false when `ANTHROPIC_BASE_URL` points at the fake server).
- MCP servers connect **lazily after the first turn** in stream-json mode. The first request often carries only
  stdio servers; plugins and claude.ai connectors show `pending` for 1–15 s depending on the network.
  `Worker` boots with cheap local turns plus the `mcp_status` control request until nothing is `pending` and
  `connectorsPending` is false, bounded by `connect_timeout`.
- Control request `{"type":"control_request","request_id":…,"request":{"subtype":"mcp_status"}}` returns
  `mcpServers[]` with `status`, `source`, `transport`, `scope`, and per-tool `annotations.readOnly`.
  Annotations are stripped from `tools[]` in `/v1/messages`, but `mcp_status` has them: Slice 3's `--read-only`
  can use them as one input. `config` is also returned and may hold URLs/headers: never log it.
- `/clear` as a user message gives a `conversation_reset` event, a new `system:init` and a `result` with
  `local_command: "clear"`, `num_turns: 0`, in 0.01–0.16 s. The next request's `messages[]` is back to the
  baseline of 2 (user message + trailing `role: "system"` message). No MCP server reconnects.
- Requests can end with a `role: "system"` message; find the current turn by the last `role: "user"` message.
- Fake usage of 0 tokens makes `total_cost_usd` exactly 0 on every `result` (1 token gave 6e-07).
- After a `/clear`, the next request must carry no earlier turn marker, or the worker breaks; `--verify` also compares
  the message count after `/clear` with the pristine first request of the process.
- The worker enforces this evidence on every turn: each model turn (warm-up, ping, refresh, call) carries a unique
  `[turn <hex>]` marker that a local request's current user message must repeat, each turn and `/clear` must bring a
  fresh `system:init` with `served_by_anthropic: false`, and every `result` (including `/clear`, which must also
  have `subtype: success`) must carry a numeric `total_cost_usd` of 0. A violation, a failed turn or a dispatched call without a `tool_result` makes
  the worker BROKEN.

## Tool results

- Large results (seen: 195 KB Bash output) arrive as `<persisted-output>` pointing at
  `~/.claude/projects/<cwd slug>/<conversation id>/tool-results/*.txt`. The conversation id is stable until
  `/clear` but appears in **no** stream event, header or `metadata` (not `session_id`, not
  `new_conversation_id`). Claude Code deletes the conversation folder on exit and leaves the empty slug folder.
- So a worker proves a spill file is its own by location, not by id: each worker without `cwd` runs in its own
  0700 folder `$XDG_CACHE_HOME/claude-mcp-call/workdir/<random>`, which gives it a unique project slug. Only
  conversation folders under that slug created after start are read. Files elsewhere keep the original
  `<persisted-output>` text (or the inline image). `close()` removes the private folder and the slug folder when
  they are empty. With `cwd`, the slug is shared with other sessions in that project; folders present at start
  are excluded, but a concurrent session started later in the same project is not distinguishable.

- MCP tool results over the token limit use a second format: `Error: result (N characters across 1 line) exceeds
  maximum allowed tokens. Output has been saved to <path>.\nFormat: …`. The file holds the raw text (seen: 200,000
  characters and 334,890 characters of JSON). Both formats go through the same ownership check.
- Ownership is positive only for a worker without `cwd` (private folder, unique slug). With a shared project `cwd`,
  other sessions and concurrent workers spill under the same slug, so the worker keeps the notice as it is.
- When two MCP servers' tool names collide on one wire name (`echo/extra__hi` and `echo__extra/hi` both give
  `mcp__echo__extra__hi`), Claude Code keeps one and drops the tool from the other server's `mcp_status` tool list.
  The worker uses those lists to pick the owner and dispatches only to it; with no lists it rejects the call as
  ambiguous.

- `mcp_status` tool lists are explicit: `tools: []` after a collision means "offers none", while a missing `tools`
  key means unknown. The worker replaces lists (and readOnly flags) only when a report includes them.
- MCP plain-text spills hold the tool's raw output, even when that output is JSON that looks like content blocks
  (seen: a 200,030-character `[{"type": "text", ...}]`); it round-trips unchanged. Only a notice declaring a JSON
  format would be decoded as blocks.
- Overlapping prefixes and changing offers: which server keeps a colliding wire name depends on connection order.
  `mcp_set_servers` reported `added` for a reconfigured server, but over 20 s neither `mcp_status` nor the
  dispatched server changed in this environment. Because `mcp_status` can lag the offer, the worker confirms every
  dispatch against the request that carries it (same tools, same definition, same server set, fresh init, and, under
  overlapping prefixes, a fresh `mcp_status`). It refuses, without running anything, when the offered definition
  changed but the candidates' tool lists did not. A refused call is planned again once against fresh discovery.

## Proxies

- Profile `settings.json` `env` can set `HTTP(S)_PROXY` and blank `NO_PROXY`, which beats the process env. Without
  `NO_PROXY`/`no_proxy` in the worker's `--settings` env, an isolated profile sent its model POSTs to a loopback
  proxy and the turn never finished; with both forced there, the worker was READY in 0.89 s with 0 proxy hits.

## WebFetch

- The side request body is `"\nWeb page content:\n---\n{markdown}\n---\n\n{prompt}\n\nProvide a concise response…"`
  without the sentinel. The fake server echoes the markdown, so `WebFetch` costs $0 and returns the page.

## MCP prompts (`/mcp__<server>__<prompt>`)

- None of the connected servers here (atuin, Slack plugin, Microsoft 365, claude_security, claude-in-chrome)
  advertise MCP prompts: no `mcp__*` entries in `system:init.slash_commands` or `initialize.commands`.
- An unknown `/mcp__atuin__nonexistent` is sent to the model API as literal text, without the sentinel, so the
  fake server takes it as a side request: $0, `result: "ok"`. Real prompt expansion is untested.
- To support prompts later: send `/mcp__srv__prompt args` as a raw user message and capture the expanded user
  text in the fake server (it carries no sentinel, so mark the turn as "expect one prompt expansion").

## Live latencies (this machine, this day)

- Boot to READY: 1.98–3.55 s when the network is healthy; 17 s when Slack/connectors were slow.
- Slack `slack_read_user_profile`: 0.34 s cold, 0.26 s warm. M365 `get_me`: 0.93–1.05 s.
  `ListMcpResourcesTool`: 0.38–0.71 s first, 0.02 s warm. Empty turn (`ping`): 0.01 s.
