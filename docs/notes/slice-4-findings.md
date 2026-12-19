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
