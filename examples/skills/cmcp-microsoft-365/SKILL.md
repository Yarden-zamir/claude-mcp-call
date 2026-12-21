---
name: cmcp-microsoft-365
description: "Read, search, draft, send or watch Outlook mail, calendar events, Teams chats and SharePoint or OneDrive files via the cmcp CLI. Prefer this over loading Microsoft 365 MCP tools directly into context."
license: MIT
---

# cmcp-microsoft-365

Call Microsoft 365 through `cmcp` using server slug `microsoft-365` (check `cmcp ls`; pass `--profile <name>` when multiple accounts exist).

- **Discover once:** `cmcp tools microsoft-365 --params --read-only` prints compact read signatures; omit `--read-only` only when asked to draft, send, schedule or edit. Use `cmcp help microsoft-365 <tool>` only for unfamiliar fields.
- **Read-only allowlist:** vendor-prefixed reads (`outlook_email_search`, `outlook_calendar_search`, `outlook_find_available_time`, `chat_message_search`, `sharepoint_search`, `sharepoint_folder_search`, `sharepoint_find_site`, `teams_list_*`) are blocked by `--read-only` and `cmcp watch` until added to `read_only.allow` in `~/.config/claude-mcp-call/config.json`.
- **Read:** `cmcp --read-only microsoft-365 <tool> key=val ...` (`get_me`, `outlook_email_search`, `outlook_calendar_search`, `chat_message_search`, `read_resource`, `search_people`).
- **Watch ($0):** `cmcp watch @m365-mail`, `@m365-calendar` or `@m365-teams` (`cmcp watch --list` for params).
- **Writes & auth:** create drafts or confirm before sending mail or Teams messages unless the user explicitly asked to send. On `needs-auth`, report the `claude mcp login ...` command from `cmcp ls` and stop.
