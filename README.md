# claude-mcp-call

Call tools of MCP servers, `claude.ai` connectors, MCP resources and Claude Code built-ins from scripts or agents,
through Claude Code, with no model call and no tokens.

Run it with its own separate Claude Code profile (`CLAUDE_CONFIG_DIR=~/.claude-cmcp`) alongside your regular Claude
Code (`~/.claude`), so you can connect Slack, Microsoft 365, Jira and other MCP servers without loading duplicate
tool schemas into your interactive sessions. You can also reuse an existing `~/.claude` login. It never reads
Claude Code credentials; it only drives the `claude` CLI.

Five ways in, one warm shared daemon behind them:

| You want to | Use |
|---|---|
| Call a tool or read a resource from a shell | `cmcp <server> <tool> key=value ...` |
| Let any agent use a connection without MCP schema bloat | Copy a minimal skill from [`examples/skills/`](examples/skills) |
| Give another agent (Codex, Gemini, Cursor, T3 Code) MCP tools | `cmcp mcp --read-only` |
| Wait for a reply, a reaction, a mail or a status change, with no model | `cmcp watch ...` |
| Do any of that from Python | `Client`, `watch()` |

**Give agents `--read-only`** (see [Read-only mode](#read-only-mode-use-it-for-agents)) unless they must write.

## Install

Requires **Python 3.15+** and **[Claude Code](https://code.claude.com)** on `PATH`. Zero Python dependencies.

```sh
# macOS / Linux (Homebrew, installs python@3.15 if needed):
brew install yarden-zamir/tap/claude-mcp-call

# Windows, or anywhere with uv:
uv tool install git+https://github.com/Yarden-zamir/claude-mcp-call
```

Installs two identical commands: `cmcp` and `claude-mcp-call`. The Homebrew wrappers run Python with `-P`, so a
`claude_mcp_call.py` in the current folder never replaces the package. Homebrew also installs the example recipes
(`$(brew --prefix)/share/claude-mcp-call/recipes`) and example agent skills
(`$(brew --prefix)/share/claude-mcp-call/skills`) and points `@recipe` lookups at the recipes folder.

On Windows, run `cmcp daemon stop` before you upgrade, because Windows does not replace files in use. Login hints are
PowerShell commands there.

## Setup and authentication

### Recommended: dedicated profile alongside regular Claude Code (no doubles)

If you also use Claude Code interactively, keep `cmcp`'s connections in a separate `CLAUDE_CONFIG_DIR` (for
example `~/.claude-cmcp`) instead of `~/.claude`. Plugins and `claude mcp add --scope user` servers then live only
in `~/.claude-cmcp`, so your regular `claude` sessions stay clean and never load duplicate MCP tools alongside your
`cmcp` skills.

1. **Sign in to Claude Code in a separate config folder.** Claude Code requires an Anthropic login to start, while
   `cmcp` routes every turn to a local loopback stub and spends `$0` tokens:

   ```sh
   CLAUDE_CONFIG_DIR=~/.claude-cmcp claude auth login
   ```

   Optional shell alias so adding servers or refreshing OAuth takes one command:

   ```sh
   alias claude-cmcp='CLAUDE_CONFIG_DIR=~/.claude-cmcp claude'
   ```

2. **Connect MCP servers, plugins or `claude.ai` connectors in that profile.** Pass `--scope user` so `claude mcp
   add` saves into `~/.claude-cmcp/.claude.json` instead of the current folder:

   ```sh
   # Remote HTTP or local stdio MCP servers (stored only in ~/.claude-cmcp):
   CLAUDE_CONFIG_DIR=~/.claude-cmcp claude mcp add --scope user --transport http atlassian https://mcp.atlassian.com/v1/mcp
   CLAUDE_CONFIG_DIR=~/.claude-cmcp claude mcp add --scope user my-server -- my-command --flag

   # Claude Code plugins (stored only in ~/.claude-cmcp):
   CLAUDE_CONFIG_DIR=~/.claude-cmcp claude plugin install slack

   # Complete OAuth for remote servers or connectors (add --no-browser over SSH):
   CLAUDE_CONFIG_DIR=~/.claude-cmcp claude mcp login atlassian
   ```

   For `claude.ai` connectors (Microsoft 365, Gmail, Google Drive, etc.), enable them in
   [claude.ai](https://claude.ai) settings for the account signed into `~/.claude-cmcp`, then run
   `CLAUDE_CONFIG_DIR=~/.claude-cmcp claude mcp login '<server name>'` if `cmcp ls` reports `needs-auth`.

3. **Make `cmcp` use that profile by default** in `~/.config/claude-mcp-call/config.json`:

   ```json
   {
     "default_profile": "cmcp",
     "profiles": {
       "cmcp": "~/.claude-cmcp"
     }
   }
   ```

   `cmcp` checks `default_profile` first, so calls to servers in `~/.claude-cmcp` answer immediately without
   starting a `~/.claude` worker and without ambiguity errors.

4. **Avoid doubles for account-level `claude.ai` connectors.** Plugins and `claude mcp add` servers stay isolated
   to `~/.claude-cmcp`. Account-level `claude.ai` connectors follow your Anthropic login, so if `~/.claude` and
   `~/.claude-cmcp` use the **same** account, those connectors also appear in regular Claude Code unless you deny
   them in `~/.claude/settings.json`:

   ```json
   {
     "deniedMcpServers": [
       {"serverName": "claude.ai Microsoft 365"},
       {"serverName": "claude.ai Slack"}
     ]
   }
   ```

   If `~/.claude-cmcp` uses a separate account (for example a work account at `~/.claude-work`), connectors never
   overlap.

   **Or keep one login and hide every server from Claude Code only.** Turn them off in `~/.claude/settings.json`:

   ```json
   {"disableClaudeAiConnectors": true, "deniedMcpServers": [{"serverName": "docs"}]}
   ```

   and let `cmcp` load them anyway, in `~/.config/claude-mcp-call/config.json`:

   ```json
   {"show_hidden": true, "servers": ["docs", "mail", "chat"]}
   ```

   `servers` is the full list of what `cmcp` offers (aliases, slugs, names or globs). Any other server of the profile,
   also one that is added later, is neither listed nor callable. Leave the key out to offer every server.

   `~/.claude-cmcp` is not needed then, and one sign-in serves both. For a single session, `claude --strict-mcp-config` also hides every server and does not affect `cmcp`.

5. **Reload the daemon and verify (no model call, `$0`):**

   ```sh
   cmcp daemon refresh        # reload after adding servers or logging in
   cmcp doctor                # checks Python, claude, config, profiles, daemon and every server
   cmcp ls                    # shows short slugs, profile, status, tool counts and exact login fixes
   cmcp --verify              # proves zero model calls and $0 cost
   ```

### Alternative: reuse your existing `~/.claude` login

If you already connect your servers in `~/.claude` and do not need a separate profile, skip the steps above and
run `cmcp doctor` and `cmcp ls`. `cmcp` reads `~/.claude` automatically and discovers any `~/.claude-*` folder
containing `settings.json`, `.credentials.json` or `.claude.json`.

### Multiple profiles and re-authentication

- **Multiple accounts (for example personal + work):** sign in with another folder (`CLAUDE_CONFIG_DIR=~/.claude-work
  claude auth login`) and target it with `cmcp --profile work ...` (or set `"default_profile"` in `config.json`).
- **Expired OAuth tokens:** `cmcp` never reads credentials directly and cannot run interactive OAuth. When a token
  expires, `cmcp ls` (or the failing call) prints the exact `CLAUDE_CONFIG_DIR=... claude mcp login '<name>'`
  command; run it, then run `cmcp daemon refresh`.
- **Vendor-prefixed read tools under `--read-only`:** check `cmcp tools <slug> --read-only` after connecting a
  server. If a real read tool is blocked (for example `outlook_email_search` on `microsoft-365`), add it to
  `read_only.allow` in `~/.config/claude-mcp-call/config.json` (see
  [Read-only mode](#read-only-mode-use-it-for-agents)).

## Command line

```sh
cmcp ls                                          # servers of every profile: slug, status, tools, fixes
cmcp tools chat [--search TEXT] [--params] [--read-only] # tools (--params adds compact signatures)
cmcp help chat read_channel                      # parameters: types, required, enums, defaults
cmcp chat read_channel channel_id=C123 limit=10  # call: values typed from the live JSON schema
cmcp chat post_message channel_id=C1 text=@msg.txt blocks:='[{"type": "divider"}]'
cmcp chat read_channel '{"channel_id": "C123"}'  # or a JSON object; `-` reads one from stdin
cmcp call ls some_tool                           # explicit form, when a server is named like a command
cmcp builtin WebFetch url=https://example.com prompt=raw
cmcp resources [chat]  /  cmcp resource chat file:///notes.md
cmcp batch < calls.jsonl                         # {"id", "server", "tool", "input"} per line -> one result per line
cmcp watch @recipe [k=v] | NAME | <server> <tool> # wait for new records ($0), see "Watch" below
cmcp emit-pyi chat > chat_tools.pyi              # typed Protocol stub for IDEs and ty
cmcp daemon status|stop|restart|refresh
cmcp doctor                                      # Python, Claude Code, config, profiles, daemon, every server
cmcp --verify [server tool ['{json}']]           # prove that no model runs (same profile, deny and read-only rules)
```

- Arguments: `key=value` is coerced by the tool's schema (`limit=10` becomes a number when the schema says
  integer, `flag=true` a boolean, `tags=a` a one-item array, repeat a key to append; a string stays a string).
  `key:=json` passes raw JSON, `key=@file` (or `@-` for stdin) reads a file, `\@` passes a literal `@`.
  A missing required parameter or a bad value fails before the call, with the expected type.
- Output: readable on a terminal (JSON pretty-printed), the raw tool text when piped, `--json` for an envelope
  `{ok, text, images, meta}`. `--save-images DIR` writes returned images losslessly. Exit codes: 0 ok, 1 the call
  failed (`error: ...` on stderr), 2 usage, 4 the call ran but saving its images failed (do not repeat it; the
  images come back inline with `--json`). `batch` exits 1 when any line failed (each line says why; lines that ran
  keep their results, also when another profile's worker failed), else 4 when a line has a `save_error`.
- Global options go anywhere on the line: `--profile NAME|DIR`, `--cwd DIR`, `--chrome`, `--builtin TOOLS`,
  `--deny SERVER`, `--mcp-config FILE`, `--read-only`, `--json`, `--save-images DIR`, `--no-daemon` (workers in this
  process), `--call-timeout`, `--connect-timeout`. `$CMCP_CLAUDE` names another `claude` command.

## Agent skills (use connections without MCP bloat)

Instead of loading 30–75 MCP tool schemas into every session, give your agent a minimal skill (`SKILL.md`, ~15–20
lines) that calls `cmcp`. The skill loads only when triggered, works across Claude Code, Codex, Gemini, Cursor and
any skill-aware harness, and lets the agent filter large outputs with `jq` or `rg` in the shell.

### Ready-to-use skills

[`examples/skills/`](examples/skills) ships minimal, copy-pasteable skills split per service:

- [`cmcp`](examples/skills/cmcp/SKILL.md) — general `cmcp` CLI fallback (discovery, calls, resources, `WebFetch`, batch, proxy)
- [`cmcp-slack`](examples/skills/cmcp-slack/SKILL.md) — Slack channels, threads, DMs, canvases, lists, files and `@slack-*` watches
- [`cmcp-microsoft-365`](examples/skills/cmcp-microsoft-365/SKILL.md) — Outlook mail and calendar, Teams, SharePoint and `@m365-*` watches
- [`cmcp-jira`](examples/skills/cmcp-jira/SKILL.md) — Atlassian / Jira issues, comments and `@jira-*` watches
- [`cmcp-grafana`](examples/skills/cmcp-grafana/SKILL.md) — Grafana dashboards, logs, metrics, alerts and `@grafana-*` watches
- [`cmcp-chrome`](examples/skills/cmcp-chrome/SKILL.md) — logged-in Chrome tabs, batch actions, screenshots and `@chrome-*` watches
- [`cmcp-watch`](examples/skills/cmcp-watch/SKILL.md) — generic zero-LLM watches across any server or resource

Install only the ones you want:

```sh
# Claude Code (from a checkout, or from $(brew --prefix)/share/claude-mcp-call/skills):
cp -r examples/skills/cmcp-slack examples/skills/cmcp-jira ~/.claude/skills/

# Shared multi-agent folder (Codex, Gemini, Pi, etc.):
cp -r examples/skills/cmcp-slack examples/skills/cmcp-microsoft-365 ~/.agents/skills/
```

### Make a skill for any connection

1. **Check the server slug and read-only tools:**

   ```sh
   cmcp ls
   cmcp tools gmail --params --read-only
   ```

   Inspect the stderr summary (`N tool(s) blocked by --read-only: ...`). If a real read tool was blocked because of
   a vendor prefix, add it to `read_only.allow` in `~/.config/claude-mcp-call/config.json`.

2. **Write a minimal `SKILL.md`** (~15 lines). Do not paste tool schemas into the skill — tell the agent to run
   `cmcp tools <slug> --params --read-only` once, state write and auth rules, and include only service-specific
   gotchas:

   ```markdown
   ---
   name: cmcp-gmail
   description: "Read, search, draft or send Gmail messages and threads via the cmcp CLI. Prefer this over loading Gmail MCP tools directly into context."
   license: MIT
   ---

   # cmcp-gmail

   Call Gmail through `cmcp` using server slug `gmail` (check `cmcp ls`; pass `--profile <name>` if needed).

   - **Discover once:** `cmcp tools gmail --params --read-only` lists read signatures (`search_threads`, `get_thread`, `get_message`, `list_drafts`, `list_labels`); drop `--read-only` only when asked to draft, label or send.
   - **Read:** `cmcp --read-only gmail search_threads query='from:alice newer_than:7d'` or `get_thread threadId=<id>`.
   - **Writes & auth:** create drafts or confirm before sending mail unless the user explicitly asked to send. On `needs-auth`, report the `claude mcp login ...` command from `cmcp ls` and stop.
   ```

3. **Place the folder** (`cmcp-gmail/SKILL.md`) in `~/.claude/skills/` or `~/.agents/skills/`. If the connection
   lives in a non-default profile, add `--profile <name>` to the skill's commands.

## MCP proxy for other agents

`cmcp mcp` is a standard MCP server (protocol 2024-11-05 to 2025-11-25) that offers Claude Code's servers to Codex,
Gemini, Cursor, T3 Code or any MCP client. Every proxy shares the one warm daemon.

```sh
cmcp mcp --only chat --read-only                 # stdio (default): configure it as a command
cmcp mcp --only chat,docs --http 127.0.0.1:8765  # Streamable HTTP at http://127.0.0.1:8765/mcp
```

- Implements `initialize`, `ping`, `tools/list` (full input schemas), `tools/call` (text and native `image`
  blocks), `resources/list` and `resources/read`. Calls run concurrently.
- One server gives its own tool names (`read_channel`); several give `<alias>__<tool>` (`chat__read_channel`).
  Without `--only`, every connected server is offered under its slug. `--builtin WebFetch` adds built-ins as one more
  source (`builtin__WebFetch`). `--profile`, `--cwd` and `--chrome` work as on the command line.
- `--only` must name at least one server; an empty `--only ""` is an error, never "everything".
- `--http` binds exactly `127.0.0.1` (`localhost` means `127.0.0.1`) and refuses IPv6 (`::1` too), `0.0.0.0`, `127.0.0.2` or
  any other address. Requests whose `Host` is not one of those names, or whose `Origin` is present but not an
  http(s) origin on one of them (`null` included), get 403. `initialize` opens a session (`Mcp-Session-Id`) that
  remembers the negotiated protocol version; an unsupported or different `MCP-Protocol-Version` header gets 400
  (on `DELETE` too). `Host` must be exactly a loopback authority and `Origin` exactly `http(s)://<loopback>[:port]`.
  Closing the proxy ends open keep-alive connections.
  With `--token TOKEN` (or `$CMCP_MCP_TOKEN`) every request needs `Authorization: Bearer TOKEN`; the token never
  reaches the daemon or Claude Code workers.

### Read-only mode (use it for agents)

**Give agents `--read-only`** unless they must write. Claude Code strips MCP `readOnlyHint` annotations, so the
classifier decides by name, before anything runs, and fails closed:

1. `read_only.deny` globs in the config block a tool; then `read_only.allow` globs permit it.
2. A name containing a write or action word is blocked: `send`, `post`, `create`, `add`, `new`, `write`, `edit`,
   `update`, `set`, `put`, `patch`, `delete`, `remove`, `drop`, `archive`, `close`, `reopen`, `resolve`, `transition`,
   `merge`, `assign`, `schedule`, `upload`, `complete`, `respond`, `reply`, `comment`, `react`, `run`, `exec`,
   `execute`, `trigger`, `install`, `uninstall`, `navigate`, `click`, `type`, `form_input`, `javascript`,
   `computer`, `file_upload`, `tabs_create`, `tabs_close`, `resize`.
3. Otherwise it is permitted only when its name starts with a read prefix (`get_*`, `list_*`, `read_*`,
   `search_*`, `find_*`, `fetch_*`, `query_*`, `describe_*`, `inspect_*`, `check_*`, `show_*`, `view_*`, `lookup_*`,
   `diff_*`, `analyze_*`, `suggest_*`, `validate_*`, `count_*`, `tabs_context_*`, `read_console_*`,
   `read_network_*`), or is exactly `whoami`, `ping`, `status`, `health`, `list_connected_browsers`,
   `get_page_text`, `read_page` or an MCP resource tool. A prefix naming the tool's own server may come first
   (`chat_read_channel` on server `chat` or `plugin:chat:chat`). Everything else is blocked: `mark_as_read`,
   `change_status` and `clear_list` contain read words but do not start with one.

Names split into words at `_`, `-`, `.` and camelCase (`searchIssuesUsingQuery` -> search, issues, using, query),
and words match whole (`list_posts` is a read; `update_settings` is a write). A vendor prefix that is not the
server's own name (`mail_search` on server `office`) fails closed; permit it with `read_only.allow`. `resolve` is a
write word, so a `resolve_*` lookup tool needs a `read_only.allow` entry too. Globs match the tool name or
`<server>/<tool>` (the key you used or the full server name):

```json
{"read_only": {"allow": ["resolve_library_id", "docs/render_*"], "deny": ["*_secret*"]}}
```

To keep a server read-only on every call, also without the flag, name it in `read_only.servers` (alias, slug, name or
glob):

```json
{"read_only": {"servers": ["mail", "calendar"], "allow": ["mail/mail_search"]}}
```

The command line, `batch`, the proxy and `--verify` all apply it. The Python `Client` applies no read-only rules.

`cmcp tools <server> --read-only` lists exactly what is permitted (and names the blocked tools on stderr);
`cmcp help <server> <tool>` gives the verdict and its reason. Blocked tools are not listed and cannot be called.
The same check runs before every dispatch: direct calls, `batch` rows (after resolving aliases to the canonical
tool and server), `builtin`, `resources`, `resource`, the proxy's `tools/call`, `resources/list` and
`resources/read`, and the `--verify` probe. A checked call is sent to the exact server name it was checked against,
in the profile it resolved in, so an alias, slug or another profile can never take it over later (after
`cmcp daemon refresh`). In read-only mode the resource tools need a `server` input (`cmcp builtin
ListMcpResourcesTool server=chat`); `cmcp --read-only resources` lists server by server.

## Watch: wake up only when something changes

`cmcp watch` polls any tool or resource through the warm daemon, turns each answer into records, and reports only
new (or, with `--edits`, changed) records. No model runs, so a watch costs $0 however long it waits. An agent runs
it as a background shell command; the command's exit wakes the agent.

```sh
# Any tool, ad hoc: records from JSON, identity and change fields by dotted path
cmcp watch tracker searchIssues jql='assignee = currentUser()' --items data.issues --id key --fp fields.status.name --edits

# A recipe: parameters in, records out (cmcp watch --list shows what is installed)
cmcp watch @slack-thread url=https://acme.slack.com/archives/C123/p1796220616163369 --timeout 2h
cmcp watch @slack-reactions url=https://acme.slack.com/archives/C123/p1796220616163369 emoji=white_check_mark
cmcp watch @slack-channel channel=C123 --contains outage --follow --exec 'terminal-notifier -message "$(cat)"'
cmcp watch @slack-dms --contains deploy
cmcp --chrome watch @chrome-page-text tab=123 --contains "Deploy complete"
cmcp watch --resource docs file:///status.md --format text

# A named watch from config.json, here several sources at once
cmcp watch radar --once --exit-nonzero-on-changes
```

### Modes and exit codes

| Mode | Prints | Exit |
|---|---|---|
| wait (default) | the first batch, as a JSON array of events | `0`; `3` on `--timeout` |
| `--follow` | one JSON line per batch (`{"event_id", "watch", "count", "events"}`) until stopped | `0` on Ctrl-C or SIGTERM |
| `--once` | the events since the saved state (`[]` when none) | `0`; `5` with changes and `--exit-nonzero-on-changes` |

Any mode exits `1` when a source fails `--max-failures` polls in a row (default 3): a watch that cannot read never
looks like a quiet one. A server that cannot be resolved (not connected, needs a login) fails only its own source,
and is resolved again on the next poll. The other sources of a group finish their poll first, and their events are
delivered before the exit; a wait that already has events exits `0`. A rate-limit answer delays only its source
(60 s, growing to 300 s) and fails only when it never clears. A detected model call stops the watch at once (exit
`1`). Usage errors exit `2`. With `--once`, a failed source keeps its saved state, the other sources still update
and report, and the command exits `1` only when every source failed.

Each event is the record's fields plus `event_id`, `change` (`new` or `edited`), `watch`, `source` and `key` (the
record id; recipes name other ids differently, such as `issue_key` on Jira comments, and an `emit` may not set
these five names). `event_id` is the same for the same record and change on every run, so receivers can drop
repeats. It
is namespaced by what the source reads (its call and parameters) and the profile, so the same reaction on two
messages, or the same record in two profiles, never shares an id.

### Options

- Filters (all must pass): `--contains TEXT` (any, ignoring case), `--regex RE` (any), `--where EXPR`
  (`field=value`, `!=`, `>`, `>=`, `<`, `<=`, `~` regex, `in a,b`, `not in`, bare `field`, `!field`).
  `--contains` and `--regex` read the record's `text` field, or the whole record when there is none.
- `--include-self` drops a recipe's "not my own records" filter. `--edits` also reports changed records.
  `--initial` also reports what is there at the first poll (it drops a recipe's start-time `floor`).
  `--since 2h|EPOCH|ISO` reports records after that time (it replaces the floor, also with `--initial`).
- State: `--follow` and `--once` keep state in `$XDG_STATE_HOME/claude-mcp-call/watches/`: `<name>.json` for a
  named watch, `<name>-<hash>.json` for a recipe or ad-hoc watch, for a named watch with parameters, `--since`, or a
  non-default profile, project, `--chrome`, built-ins or denied servers (the hash covers all of them, so two
  watches never share a file), or `--state FILE`. Files are written atomically, `0600`. A state file records that
  identity; one written by another watch is not used (the watch starts fresh and says so) and is replaced only after
  a poll that read something. A run locks `<state>.lock` from reading the state through delivery: a second
  `--once` waits for the first (up to 2 min), a second `--follow` or wait (or Python `watch()` on the same file) is
  refused, so an event is never claimed twice. Inside the file, each source's cursors, seen ids, owed reads and
  floor are kept per resolved route (exact server names and profile folders), and event ids include it: when a
  `default_profile` change or a refresh routes a source to another profile, it starts fresh there instead of
  hiding that profile's records behind the other's.
- Actions per batch: `--exec CMD` (the batch JSON on stdin) and `--webhook URL`. With `--webhook-secret SECRET` (or
  `$CMCP_WEBHOOK_SECRET`; `${VAR}` expands) every POST carries `X-Watch-Signature: sha256=<HMAC-SHA256 of the
  body>` and `X-Watch-Event-Id`. Deliveries a batch owes are saved in the same write that marks its records seen,
  before anything is printed, so an interruption never loses one. A failed POST is retried: three times in wait
  and once modes, and on every later poll in `--follow` (also after a restart). `--exec` is taken off the list
  (and saved) before it runs, so an interrupted command never runs twice. A saved delivery is bound to its URL or
  command: after either changes, it is dropped, never sent somewhere else. `--cooldown S` spaces action runs in
  `--follow`.
- `--interval S` (overrides every source's own; default: the recipe's, else 10), `--timeout DUR`,
  `--coalesce-ttl S` (identical reads within S seconds share one upstream call across every watcher on the daemon;
  default 3), `--max-text N`.
- A watch only runs reads: it calls its tools again and again, so read-only mode is always on for watches. Every
  polled tool needs a positive verdict from the fail-closed classifier (a read prefix such as `get_`, `list_`,
  `read_` or `search_`, a known read name, or an explicit `read_only.allow` entry); writes, actions and names it
  does not recognize (`mark_as_read`, `outlook_email_search`) are refused before anything runs. Add a real read
  that the classifier does not recognize to `read_only.allow`. Every server key resolves to its exact name in the
  source's profile first, the tool to the canonical name that server offers (the spelling given, or Claude Code's
  sanitized form), the policy checks that name against the key and the exact server name (so `read_only.deny`
  globs on either apply), and the call is dispatched with exactly that tool, server and profile folder. Python
  `watch()` and `Watcher` apply the configured `read_only` rules too.
  `ListMcpResourcesTool` and `ReadMcpResourceTool` need a server (`"resource": {"server", "uri"}` or a `server`
  input) and are checked against it; a spec that mixes a resource with another tool is refused, and so is a
  `paginate` that would change a resource tool's `server`.
- `--follow` or `--once` given on the command line replaces the other mode a named watch sets; both given is an
  error.

### Recipes

A recipe is pure JSON: no code, no vendor logic in `cmcp`. `@name` looks in `$CMCP_RECIPES_PATH`, then
`~/.config/claude-mcp-call/recipes/*.json`, then the repository's `examples/recipes` (when run from a checkout).
`--recipe FILE [@name]` loads one file. A file holds one recipe or `{"recipes": {"name": {...}}}`.

The examples in [`examples/recipes`](examples/recipes) cover Slack (`slack-thread`, `slack-reactions`,
`slack-channel` with replies inside its threads, `slack-dms` read directly from your active DMs, `slack-dms-search`,
`slack-mentions`, `slack-my-threads`, `slack-search`), Microsoft 365 (`m365-mail`, `m365-calendar`, `m365-teams`;
their search tools need `{"read_only": {"allow": ["outlook_email_search", "outlook_calendar_search",
"chat_message_search"]}}` in the config),
Jira (`jira-issues`, `jira-comments`), Grafana (`grafana-alert-groups`, `grafana-incidents`) and Claude in Chrome
(`chrome-page-text`, `chrome-console`). Measured on the live Slack battery (`tests/e2e`): a thread reply woke the
waiter 4.8 s after it was sent, a reaction 5.2 s, a reply inside a channel thread 4.0 s, a DM through the direct
DM read 8.9 s and the same DM through Slack search 13.9 s. `tests/e2e/test_live_recipes.py` checks the Microsoft
365 recipes (and Jira, when connected) against live accounts, read-only.

A source has these keys (a recipe is a source with `params`; a named watch may combine several in `sources`):

```json
{
  "description": "new replies in one thread",
  "interval": 5,
  "params": {"url": {"regex": "archives/(?P<channel>[A-Z0-9]+)/p(?P<a>\\d{10})(?P<b>\\d{6})"},
             "emoji": {"description": "only these", "where": "emoji in {{params.emoji}}"}},
  "setup": [{"as": "me", "server": "chat", "tool": "read_profile", "refresh_every": 600,
             "extract": {"format": "blocks", "fields": {"uid": "^User ID:\\s*(\\S+)"}}}],
  "poll": {"server": "chat", "tool": "read_thread",
           "input": {"channel": "{{params.channel}}", "ts": "{{params.a + '.' + params.b}}", "oldest": "{{cursor or floor}}"}},
  "extract": {"format": "blocks", "unwrap": ["messages"], "split": "\\n(?=--- Reply )",
              "fields": {"ts": "^TS:\\s*([\\d.]+)", "author_id": "\\((U\\w+)\\)", "text": "^> (.*)"}},
  "id": "{{ts}}", "cursor": "{{ts}}", "floor": "{{epoch}}", "fingerprint": "{{text}}",
  "not_self": ["author_id != {{setup.me.uid}}"],
  "emit": {"kind": "thread"}
}
```

- `params`: `default`, `required`, `description`; a `regex` adds its named groups as parameters (an explicit
  parameter wins); a `where` filter applies only when the parameter is given. Pass them as `key=value`.
- `setup`: calls before the poll, run in order (a step may use earlier ones), each result available as
  `{{setup.<as>}}` (the first record, or every record with `"many": true`). `refresh_every` re-runs a step. An
  `extract.where` picks the record (`cloud_id = {{params.cloud_id or cloud_id}}`); `on_empty` is the failure
  reported when a required step finds nothing.
- `poll`: one call (`server` + `tool` + `input`, or `"resource": {"server", "uri"}`). `foreach` names setup lists
  to call once per item, in parallel (`{{item.*}}`, each with its own `{{cursor}}`); `key` and `max` bound it.
  `paginate` (`param`, `cursor_path` or `cursor_regex`, `max_pages`) follows next-page cursors. `parser_cmd` pipes
  the raw answer through a shell filter. An input value that renders empty is left out.
- `extract`: `json` (`items` dotted path, or a list of paths tried in order; `fields` by dotted path), `ndjson`
  (newline-separated or concatenated objects), `blocks` (`split`, `pattern` with named groups, `fields` by regex
  with `sub`, `type`, `default`, `from`; `each` makes one record per repeated match; `context` reads fields once
  from the whole answer), `text` (the whole answer is one record; a change is an edit). `unwrap` takes the text out
  of a JSON wrapper. `where` drops records before they are seen.
- `id`, `fingerprint` (what counts as an edit), `cursor` (a growing value). The first poll of each stream is the
  baseline and reports nothing, unless the source has a `floor` and the record's `cursor` is after it: then
  records are judged by time, so nothing posted after the watch started is lost, even in a thread read for the
  first time.
- `fanout`: a second read per record, in one parallel batch, when the record is new or its `trigger` changed
  (`when` filters which records qualify; `{{parent.*}}` is that record; `max` bounds a poll). Its records go
  through the same differ. With a `floor`, a parent is read the first time it is seen, and its children are judged
  by time (a reply posted while the watch started still fires). Without one, `prime: true` reads it then as a
  baseline; otherwise its trigger is remembered and it is read when that changes. A planned read is saved with its
  parent until it succeeds, so it is retried even when an incremental parent query never lists that parent again;
  its failures count toward `--max-failures`, and a rate limit backs the source off.
- `profile`: the source's Claude Code profile (name or folder); its setup, poll and fanout calls use it unless a
  step names its own.
- Each answer is processed on its own: an unreadable answer (or a failed read) leaves that stream unchanged and
  unseen, to be read again, while the other streams and sources commit their results.
- `where`, `contains`, `regex` filters, `not_self` (dropped by `--include-self`), `emit` (fields added to events),
  `edits`, `seen_as` (sources with the same value share one seen list, so they never report a record twice).

Templates are a small expression language, never `eval`: names (`fields.status.name`, `params.url`,
`setup.me.uid`, `item.x`, `parent.ts`, `record.x`), `'strings'`, numbers, `a + b`, `a or b` (first non-empty),
parentheses, and filters (`| lower`, `upper`, `strip`, `nodot`, `int`, `float`, `json`, `len`, `first`, `last`,
`join:SEP`, `split:SEP`, `default:X`, `replace:A:B`, `truncate:N`, `urlencode`). Built-ins: `now`, `epoch`,
`today`, `days_ago:N`, `days_ahead:N`, `epoch_ago:S`, `iso_ago:S`, `cursor`, `floor`. A string that is exactly one `{{...}}`
keeps its type.

### Named watches and groups

`watches` in `~/.config/claude-mcp-call/config.json` names watches. A watch is a source (ad hoc or
`"recipe": "name"` with `"params"`), or a group under `"sources"`, plus option keys (`follow`, `once`,
`include_self`, `contains`, `where`, `interval`, `timeout`, `exec`, `webhook`, `webhook_secret`, `cooldown`,
`state`, `since`, `max_failures`). Command-line options win. `${VAR}` expands when the watch runs. A group polls
every source in the same parallel batches; each source keeps its own interval and state.
[`examples/recipes/radar.example.json`](examples/recipes/radar.example.json) is a cross-tool radar (mentions,
DMs, Jira, mail, calendar, Teams); run `cmcp watch radar --once --exit-nonzero-on-changes` from cron or an agent.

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
- `watch()` yields batches of `Event`s (`event["text"]`, `event.change`, `event.to_json()`):

  ```python
  from claude_mcp_call import watch

  for events in watch(recipe="slack-thread", params={"url": "https://..."}, contains=["approved"], timeout=7200):
      print(events[0]["author"], events[0]["text"])
      break

  for events in watch("tracker", "searchIssues", {"jql": "assignee = currentUser()"},
                      extract={"items": "data.issues"}, id="{{key}}", fingerprint="{{fields.updated}}", edits=True):
      ...
  ```

  `once=True` (with `state=`) polls one time; `parser=fn` turns an answer's text into records (a list of dicts)
  for any format the extractors do not cover. `WatchError` means a source keeps failing (with `once=True`, also a
  poll where every read failed: an outage never looks like an empty batch); `WatchSpecError` a bad spec. `Watcher`
  is the polling object under both.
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
  connection. `--chrome` pools stay pinned to a single worker with auto-`/clear` turned off, so Chrome's MCP tab
  group stays attached across calls and screenshots until the worker goes idle. A pool's worker timeouts come from
  the client that created it.
- Servers a worker reports `failed` or `needs-auth` are denied for 15 min in workers of the same profile and mode
  started later, so they boot without waiting on dead endpoints; calls to them keep failing with the login or
  inspect command. After those 15 min, the next call to such a server checks it again on a new worker.
- If any worker reports a possible real model call (`ModelWasCalled`), its pool refuses all work until `refresh`.
- After `claude mcp login` or adding a server, run `refresh` (`Client.refresh()`, or
  `cmcp daemon refresh`): it starts a new generation of caches, discovery and workers. Calls
  still running finish on the old workers and answer only their own callers.
- `Client(socket_path=...)` may name another socket (relative paths are taken from the current folder). An existing
  folder there is never changed: it must belong to you and be writable only by you. That daemon's pid, log and start
  lock live in `$XDG_CACHE_HOME/claude-mcp-call/sockets/<hash of the socket path>/`, never next to the socket.
- `cmcp daemon status|stop|restart|refresh` (or `python -m claude_mcp_call.daemon ...`) inspects or controls it
  (`stop` waits until the daemon is confirmed gone). It runs with the environment
  of the process that started it, minus nested Claude Code session variables and `CLAUDE_CONFIG_DIR`.
- Only your user can reach the socket. Any client on it can start workers with any `claude` command, as you.
- On Windows, where Python has no Unix sockets, the daemon listens on a random loopback port. The file at the socket
  path holds that port and a random key. Client and daemon prove to each other that they know the key before the
  first request. The folder is in your user profile, which other users cannot read.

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
`read_only`, `watches`, with `${ENV_VAR}` expansion; [`config.schema.json`](config.schema.json) describes it, add
`"$schema"` for editor help). Profiles are discovered from `~/.claude`, every `~/.claude-*` folder with
`settings.json`, `.credentials.json` or `.claude.json`, and `$CLAUDE_CONFIG_DIR`.

## Prove that no model runs

```sh
cmcp --verify
cmcp --verify <server> <tool> '<json input>' [--profile work]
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
runs the tools and sends the `tool_result`s back, and the fake server ends the turn. The package makes no outbound
HTTP request except the `cmcp watch --webhook` POSTs to the URL you give.

## Limits

- Watches poll; they are as fresh as `--interval`. A `floor` compares record times with this machine's clock, so
  a clock that runs ahead of the server can miss a record posted in the first seconds of a watch.
- `@slack-dms` reads top-level messages of your active DMs (one with a message in the last `days=7`, newest 8,
  refreshed every 2 min). A reply inside a DM thread, or a DM channel older than that, is found by
  `@slack-dms-search` (which lags with Slack search).

- Managed (enterprise) settings can override `ANTHROPIC_BASE_URL`. `--verify` detects this.
- When a plugin and a claude.ai connector point at the same server, Claude Code suppresses the plugin. Turn off
  the connector with `deny=[...]`; `Registry.denies()` computes it from enabled plugins.

## Releases

A push to `main` that changes a shipped file (`src`, `examples`, `config.schema.json`, `.homebrew`, `pyproject.toml`)
is released when the tests pass: version commit, tag, GitHub release and Homebrew formula. The commit types since the
last tag set the version: `!` or `BREAKING CHANGE:` gives a major, `feat` a minor, all else a patch. To choose the
version yourself, set it with `uv version X.Y.Z` in the push. If a release stops half way, rerun the failed jobs.
