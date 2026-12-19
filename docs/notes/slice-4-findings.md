# Slice 4 findings (Claude Code 2.1.351, 2026-12-19)

Decisions and measurements behind `watch.py`, `extract.py`, the example recipes and the packaging files.

## Live measurements

`CLAUDE_MCP_CALL_E2E=1 uv run pytest tests/e2e -v -s`, own daemon in a temporary cache, default profile, Slack
plugin, messages to the self-DM. All 8 tests passed in 90.6 s. Wake-up latency is the time from the send command
to the watcher's first output line:

| Test | Recipe | Interval | Woke after |
|---|---|---|---|
| DM, direct read of active DMs | `@slack-dms` | 10 s | 8.9 s |
| the same DM, through Slack search | `@slack-dms-search` | 15 s | 13.9 s |
| thread reply | `@slack-thread` | 5 s | 4.8 s |
| chosen emoji only (`eyes` ignored) | `@slack-reactions` | 5 s | 5.2 s |
| reply inside a channel thread (fanout) | `@slack-channel` | 5 s | 4.0 s |
| named `--follow` watch, `--exec` + signed webhook | `@slack-channel` via config | 5 s | 5.1 s |

Also passed: restart of the named watch repeated neither the exec nor the webhook; an unreadable thread exits 1
after 2 failed reads; `--timeout 8` exits 3; a `claude_mcp_call.py` and a `claude_mcp_call/` package in the
current folder do not replace the installed command. `cmcp --verify`: $0, `served_by_anthropic=false` on every
init, `/clear` reset `messages[]` 11 -> 2 in 0.007 s.

Slack answer shapes the recipes rely on (anonymized copies live in `tests/test_watch.py`):

- `slack_read_channel`: `=== Message from NAME <mail> (UID) at TIME ===`, `Message TS:`, quoted text lines, and
  `> Thread: N replies (latest: TIME)`. Thread replies are not top-level messages, so a channel watch needs the
  fanout read. A user id as `channel_id` reads that user's DM (the self-DM for your own id).
- `slack_read_thread`: `=== THREAD PARENT MESSAGE ===`, then `--- Reply i of n ---` blocks with `From:`, `Time:`,
  `Message TS:`.
- `slack_search_public_and_private` (detailed): `### Result i of n` blocks with `Channel: ... (ID: D..)`,
  `Message_ts:`, `Permalink: [link](...)`; the next-page cursor is in `pagination_info` in backticks.
- `slack_get_reactions`: `:emoji: × N — Name (UID), Name (UID)`.
- Microsoft 365 search tools answer concatenated JSON objects with no separator; `ndjson` accepts that.

## Decisions

- **No vendor code in the package.** Every Slack, Microsoft 365, Jira, Grafana and Chrome detail is data in
  `examples/recipes/*.json`. `tests/test_watch.py::test_core_package_has_no_vendor_names` fails if a vendor name
  appears in `src/claude_mcp_call/`.
- **Baseline vs floor.** The first poll of a stream (the main call, each `foreach` item, each fanout parent)
  reports nothing. A source with `floor` (`{{epoch}}` in the chat recipes) judges records that have a numeric
  `cursor` by time instead, so a message posted after the start fires even when its thread or DM is read for the
  first time. `--since` sets the floor and also reports cursor-less records at the first poll.
- **"watching" is logged after the first successful poll**, so a caller that waits for it cannot post into the
  baseline.
- **Fanout state** stores a parent's trigger only after a successful read, so a failed read is retried. In the
  baseline poll a parent's trigger is remembered without a read (unless `prime`, or `--since`).
- **Writes never run from a watch.** A polled tool whose name has a write or action word is refused before any
  call (allow a read tool with such a name through `read_only.allow`); `--read-only` applies the full classifier.
  Server keys resolve once to the exact name and profile folder, as the CLI does since Slice 3.
- **Exec vs webhook.** `--exec` runs once per batch and is never retried. A failed webhook is retried (3 attempts
  in wait and once modes; on every later poll in `--follow`), and pending deliveries are saved in the state file.
  `event_id` (per event and per batch) is deterministic so receivers can drop repeats.
- **Exit codes.** 0 events or done, 1 a source failed `--max-failures` times (or stayed rate-limited 5x that), 2
  usage, 3 `--timeout` in wait mode, 5 `--once --exit-nonzero-on-changes` with changes. `--once` with every source
  failing exits 1 and leaves the state unchanged.
- **Template roots shadow record fields** (`params`, `setup`, `item`, `parent`, `record`). The thread recipe's
  "is the parent" field is therefore `is_parent`, not `parent`. `record.x` always reaches the record.
- **Rate.** `@slack-dms` reads at most 8 active DMs plus the self-DM every 10 s (about 54 reads a minute), and
  shares identical reads across watchers through the daemon's 3 s coalescing. Lower `--interval` for faster DMs
  at the cost of more reads.

## Not verified live

- `m365-*`: the call shapes were read live (`get_me`, `outlook_email_search`, `outlook_calendar_search`,
  `chat_message_search`), the recipes compile, but no live watch test runs them.
- `jira-*` and `grafana-*`: the Atlassian and Grafana servers were not connected in Claude Code on this machine.
  Their tool names and answer paths come from the design and the old `work_radar.py`; check them with
  `cmcp tools atlassian` / `cmcp tools grafana` before relying on them.
- `chrome-*`: needs `cmcp --chrome` and a tab id; not run.
- The Homebrew formula and the release workflow were checked by reading and by running `python -P -m
  claude_mcp_call` from a folder with a shadowing file; `brew install` and the tap sync run in Slice 5.

## Review round 1 changes

1. **Resource tools are authorized against their server.** `ListMcpResourcesTool` and `ReadMcpResourceTool` need a
   server (`"resource": {"server", "uri"}` or a `server` input). It is resolved, checked with the tool, and the call
   is sent with the exact name. A spec that mixes `resource` with another tool, another server or an input is
   refused when it is compiled.
2. **Resolution in the requested profile.** `Client.resolve(key, profile=...)` resolves in that profile. Every
   watch call resolves its key (in the source's profile), checks the canonical tool against the key and the exact
   name, caches that decision per (tool, key, exact name, profile folder), and dispatches with `exact=True`.
3. **A source `profile` reaches setup, poll and fanout** unless a step names its own (also through a named watch
   that uses a recipe).
4. **State identity.** Each compiled watch has an identity (spec, parameters, filters, profile, `include_self`).
   Default state files are `<name>.json` for a named watch without overrides, else `<name>-<hash>.json`. A state
   file of another identity is not loaded (logged). Saved deliveries are bound to a hash of their webhook URL or
   exec command and dropped, never forwarded, when it changed.
5. **Outbox.** New seen ids and the deliveries they owe are saved in one write, before output. `--exec` is removed
   from the outbox and saved before it runs. Owed deliveries from an interrupted run go out first on restart. No
   save happens on an aborted poll.
6. **`ModelWasCalled`** propagates from dispatch and resolution through every stage; `run` exits 1.
7. **An unresolvable server** fails only its source (counted, logged as `resolve failed`) and is resolved again on
   the next poll. Policy errors stay usage errors; model calls stay fatal.
8. **Failure counts** reset only after the source's answers were processed.
9. **Staging.** Each stream (main poll, foreach item) and each fanout read is processed against a snapshot and
   rolled back if its answer cannot be read; `_diff` computes all changes before applying them. A source that hits
   `max_failures` no longer aborts the poll: the others finish, and `WatchFailed.events` carries their committed
   events, which `run` delivers before exiting 1 (a wait that has events exits 0). `--once` reports healthy sources
   and keeps failed ones unchanged, also with `--max-failures 1`.
10. **Fanout at first sight with a floor.** A parent seen in the baseline poll is read at once when a time floor
    applies; its children are judged by time, so a reply posted while the watch started fires.
11. **`--initial`** drops the implicit floor (also from `{{cursor or floor}}` inputs); `--since` still applies.
12. **Intervals.** `--interval` overrides every source's own interval. The run loop sleeps until the earliest due
    source; a rate limit moves only its own source's deadline.
13. **Python `watch()`** leaves `id` unset when none is given, so text and JSON defaults apply.
14. **Calendar recipe.** `beforeDateTime` is `{{days_ahead:params.days}}` (new built-in `days_ahead:N`), and the
    fingerprint uses the extracted `start_time` / `end_time`.
15. **Live recipe gate.** `tests/e2e/test_live_recipes.py` (gated by `CLAUDE_MCP_CALL_E2E=1`) runs the recipes
    read-only with `--initial --once` and checks the extracted events. Run on 2026-12-19: `m365-mail` 25 events,
    `m365-calendar` 1 event with `days=1` and 25 with `days=14`, `m365-teams` 8 events, all with the promised fields.
    `jira-issues` is skipped: the Atlassian server is not connected in Claude Code on this machine, so the Jira gate
    is still open.

## Review round 2 changes

1. **Model evidence wins in the engine.** `Worker._wait` checks a recorded violation on every wakeup and before an
   exit or timeout error, so a process that reported `served_by_anthropic=true` and then exited (also during
   `/clear`) raises `ModelWasCalled`, never a retryable `WorkerError`. `fake_claude` gained `FAKE_EXIT_AFTER_INIT`
   and `FAKE_CLEAR_BAD_EXIT`.
2. **Python uses the configured policy.** `Watcher` and `watch()` load `read_only` from the config unless a policy
   is passed (`watch(policy=..., strict=..., config=...)`).
3. **Canonical tool names.** A recipe tool resolves to the name its server offers (as given, or sanitized); that
   name is classified and dispatched. A missing tool fails the source for the poll and is looked up again.
4. **Pagination cannot move a resource read**: `paginate.param` `server` is refused for the resource tools; every
   page keeps the bound server and profile.
5. **Identity includes routing.** `build_watch(context=...)` (the CLI passes the client's profile, cwd, chrome,
   built-ins, deny and MCP configs; `watch()` reads them from its client) and the `--since` as written are part of
   the identity; such watches get `NAME-<hash>.json`.
6. **Event ids** are namespaced by source name, a hash of what it reads (call keys and parameters) and the routing
   context; they stay the same across retries and restarts.
7. **State lock.** `StateLock` holds `<state>.lock` (flock) from reading the state through delivery, in `run` and
   in `watch()`. `--once` waits up to 2 minutes; follow and wait refuse a held state.
8. **No commit on a failed poll.** `--once` with every source failed exits 1 without writing; follow and wait save
   only after a poll that read something, so another watch's file is never replaced by a failed run.
9. **Python keeps the outbox.** `watch()` writes back the outbox a command-line run owes; a mismatched state that
   still owes deliveries is refused.
10. **Owed fanout reads.** A planned fanout read is saved with its parent (`pending`: trigger, record, baseline,
    item) until it succeeds and is replayed without rediscovering the parent. Fanout failures count toward
    `max_failures` and rate limits back the source off; counters reset only when every read of the source worked.
11. **Explicit modes.** A command-line `--once` clears a named watch's `follow` (and the reverse); both explicit
    is still refused.
12. **Jira site selection.** The `site` setup filters `getAccessibleAtlassianResources` by `cloud_id` (else the
    first), the query and links both use it, and an unmatched `cloud_id` fails with `on_empty`'s message.
13. **Jira live gate (still open).** `tests/e2e/test_live_recipes.py` now requires, with
    `CLAUDE_MCP_CALL_E2E_JIRA=1`, a connected Atlassian server and `CLAUDE_MCP_CALL_E2E_JIRA_ISSUE` (a known issue
    with comments), and checks one `jira-issues` event and at least one `jira-comments` event for it. Here the
    Atlassian plugin is installed but disabled in both profiles, and the server at `https://mcp.atlassian.com/v2/mcp`
    answers `needs-auth`, so the gate fails as designed until someone logs in interactively.

## Review round 3 changes

1. **Exit vs. the stdout reader.** When the process has exited, `Worker._wait` lets the stdout reader drain (up to
   3 s, `EXIT_DRAIN_SECONDS`) and checks the evidence again before raising `WorkerError`; on a timeout it waits
   0.5 s more for a line already read. Tests delay the handling of the bad `system:init` by 450 ms, for a turn and
   for the boot `/clear`; both fail without the fix.
2. **Owed fanout reads before resolution.** The pending read is saved with its parent before the child call is
   resolved; a missing child tool (or an unresolvable server) in planning or replay counts as a failure.
3. **Partial failures count.** A failed item read, an unreadable answer or an unplannable fanout counts once per
   source, preferring a rate limit (which backs the source off); healthy items still report; counters reset only
   after a poll where every read of the source worked.
4. **Route-bound state.** Before each poll every server key of a source (setup, poll, fanout; templates from its
   parameters) is resolved; the set of (key, profile asked, exact name, profile folder) is the route. Source state
   (`sources["name@route"]`), seen ids (`seen["seen_as@route"]`), floors and owed reads are kept per route, and
   event ids include it.
5. **Python `once` outage.** `watch(once=True)` raises `WatchError` (or the source's `WatchFailed`) when no source
   read anything, before yielding; quiet and partial polls still yield.
6. **Positive reads only.** Watches always classify with read-only mode on (a passed policy keeps its globs but is
   enabled). Unrecognized names need `read_only.allow`; the Microsoft 365 recipes document the three entries they
   need, and the radar example config carries them.
7. **Jira comment events** carry `issue_key`; `key` stays the comment's record id (`K-1:9`). An `emit` that sets a
   reserved event key (`event_id`, `change`, `watch`, `source`, `key`) is refused.
8. **Live Jira gate**: still open. It needs the interactive Atlassian login (see round 2, item 13).
9. **The HTTP proxy is IPv4 loopback only.** `parse_bind` and `HttpProxy` accept only `127.0.0.1` (`localhost`
   normalized to it); `::1` is refused, and `[::1]` Host or Origin headers get 403.

Also: a source-folder install reads its version from a `VERSION` file beside the package (the Homebrew formula
writes it and its test checks both commands' `--version`), and the `cmcp watch --help` resource example is fixed.
