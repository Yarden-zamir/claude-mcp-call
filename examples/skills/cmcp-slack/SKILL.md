---
name: cmcp-slack
description: "Read, search, post, react to or watch Slack channels, threads, DMs, canvases, lists and files via the cmcp CLI. Prefer this over loading Slack MCP tools directly into context."
license: MIT
---

# cmcp-slack

Call Slack through `cmcp` using server slug `slack` (check `cmcp ls` if aliased or in a named profile; pass `--profile <name>` when multiple workspaces exist).

- **Discover once:** `cmcp tools slack --params --read-only` lists every read tool with compact parameter signatures; drop `--read-only` only when asked to write. Use `cmcp help slack <tool>` only for unfamiliar fields.
- **Read:** `cmcp --read-only slack <tool> key=val ...` (for example `slack_read_channel`, `slack_read_thread`, `slack_search_public_and_private`, `slack_list_user_channels`). All Slack read tools pass `--read-only` with no extra config.
- **Slack URLs:** turn `.../archives/<CHANNEL>/p<10digits><6digits>` into `channel_id=<CHANNEL> message_ts=<10digits>.<6digits>`.
- **Watch ($0):** `cmcp watch @slack-thread url=<url>`, `@slack-reactions`, `@slack-channel channel=<id>`, `@slack-dms`, `@slack-mentions`, `@slack-my-threads` or `@slack-search` (`cmcp watch --list` for params).
- **Writes & auth:** never post, reply, react, upload or edit unless the user explicitly asked. On `needs-auth`, report the `claude mcp login ...` command from `cmcp ls` and stop.
