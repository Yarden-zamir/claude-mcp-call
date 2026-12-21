# Example skills for `cmcp`

Minimal, ready-to-use agent skills ([Agent Skills format](https://agentskills.io)) that let Claude Code, Codex, Gemini, Cursor or any skill-aware agent call your `cmcp` connections without loading 30–75 MCP tool schemas into every session.

Each skill stays under 25 lines and points the agent at one-call schema discovery (`cmcp tools <slug> --params --read-only`) instead of pasting schemas into the prompt.

## Included skills

| Skill | Server / mode | Purpose | Extra `config.json` needed? |
|---|---|---|---|
| [`cmcp`](cmcp/SKILL.md) | any | General `cmcp` CLI skill (discovery, calls, resources, `WebFetch`, batch, proxy) | None |
| [`cmcp-slack`](cmcp-slack/SKILL.md) | `slack` | Read, search, post, react to or watch Slack | None (all 15 read tools pass `--read-only`) |
| [`cmcp-microsoft-365`](cmcp-microsoft-365/SKILL.md) | `microsoft-365` | Read, search, draft, send or watch Outlook, Teams and SharePoint | Add vendor-prefixed reads to `read_only.allow` (see below) |
| [`cmcp-jira`](cmcp-jira/SKILL.md) | `atlassian` | Read, search, comment on, create, transition or watch Jira issues | None |
| [`cmcp-grafana`](cmcp-grafana/SKILL.md) | `grafana` | Query dashboards, Prometheus/Loki/Tempo, alerts and incidents | None |
| [`cmcp-chrome`](cmcp-chrome/SKILL.md) | `--chrome` | Drive, inspect or watch tabs in logged-in Chrome | None |
| [`cmcp-watch`](cmcp-watch/SKILL.md) | `cmcp watch` | Wait for or follow changes across any server at `$0` | Same `read_only.allow` for non-standard read names |

## Install

Copy only the skills you use into your agent's skills folder:

```sh
# From a checkout (or from $(brew --prefix)/share/claude-mcp-call/skills after Homebrew install):
cp -r examples/skills/cmcp-slack examples/skills/cmcp-jira ~/.claude/skills/

# Shared multi-agent folder (Codex, Gemini, Pi, etc.):
cp -r examples/skills/cmcp-slack examples/skills/cmcp-microsoft-365 ~/.agents/skills/
```

If you keep `cmcp` in a dedicated profile (`~/.claude-cmcp`), set `"default_profile": "cmcp"` in `~/.config/claude-mcp-call/config.json` so every skill routes there without extra flags. If a service lives in a second profile (for example a work account), add `--profile work` to that skill's commands.

## Microsoft 365 `read_only.allow`

The `claude.ai Microsoft 365` connector uses vendor prefixes (`outlook_*`, `chat_*`, `sharepoint_*`, `teams_*`) that do not start with a generic read word, so `--read-only` and `cmcp watch` block them until listed in `~/.config/claude-mcp-call/config.json`:

```json
{
  "read_only": {
    "allow": [
      "outlook_email_search",
      "outlook_calendar_search",
      "outlook_find_available_time",
      "chat_message_search",
      "sharepoint_search",
      "sharepoint_folder_search",
      "sharepoint_find_site",
      "teams_list_*"
    ]
  }
}
```
