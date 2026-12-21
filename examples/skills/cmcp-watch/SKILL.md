---
name: cmcp-watch
description: "Wait for or monitor changes in Slack, Microsoft 365, Jira, Grafana, Chrome or any MCP tool or resource at zero model tokens via cmcp watch."
license: MIT
---

# cmcp-watch

Run zero-LLM watches through the warm `cmcp` daemon with short-TTL read coalescing.

- **Recipes first:** run `cmcp watch --list` to see installed `@<recipe>` targets, then `cmcp watch @<recipe> param=val ...`.
- **Ad-hoc any server:** `cmcp watch <srv> <tool> [args...] --format json|ndjson|blocks|text [--items path] --id <field> [--fp <fields>] [--where expr]`.
- **Modes & exit codes:**
  - wait (default): blocks until the first matching batch, prints a JSON array, exits `0` (`--timeout 2h` exits `3`; `--max-failures` exits `1`).
  - `--follow`: streams NDJSON `{event_id, watch, count, events}` with atomic state under `$XDG_STATE_HOME/claude-mcp-call/watches/`.
  - `--once`: single poll + state diff (`--exit-nonzero-on-changes` exits `5` on changes).
- **Filters, actions & safety:** filter with `--contains TEXT`, `--regex PAT`, `--where EXPR`; trigger `--exec CMD` (JSON on stdin) or `--webhook URL` (`--webhook-secret` expands `${ENV_VAR}`). Watches enforce read-only mode; add unrecognized read tools under `read_only.allow` in `~/.config/claude-mcp-call/config.json`.
