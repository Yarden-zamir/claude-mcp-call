---
name: cmcp-chrome
description: "Drive, inspect or watch tabs in the user's logged-in Chrome browser via cmcp --chrome. Use only when targeting the user's real Chrome session; prefer dedicated preview or headless browser tools otherwise."
license: MIT
---

# cmcp-chrome

Drive the user's logged-in Chrome browser through Claude Code's browser extension via `cmcp --chrome`.

- **Keep session affinity:** always pass `--chrome` and never `--no-daemon`. The warm daemon pins `--chrome` to one worker with auto-`/clear` disabled so the MCP tab group stays attached across calls and screenshots.
- **Discover once:** `cmcp --chrome tools chrome --params` lists every tool's parameter signature in one call (add `--read-only` for read-only inspection).
- **Tab hygiene:** start with `cmcp --chrome chrome tabs_context_mcp createIfEmpty:=true`, open your own tab with `tabs_create_mcp`, never touch pre-existing tabs, and close only tabs you created with `tabs_close_mcp tabId:=<id>`.
- **Fast workflow:** batch clicks, typing, keys and waits with `browser_batch` (`'{"actions":[...]}'`). Prefer `read_page` / `find` refs, falling back to screenshot coordinates if a ref click misses on an SPA.
- **Screenshots:** `cmcp --chrome --save-images <dir> chrome computer '{"action":"screenshot","tabId":<id>}'` writes a `.jpg`; inspect it with your image-reading tool.
- **Gotchas & watches:** `read_network_requests` starts recording on its first call (call early or reload once); virtualized viewers truncate `get_page_text` (use read-only `javascript_tool` when full text is needed). Watch pages or console at `$0` with `cmcp --chrome watch @chrome-page-text tab=<id>` or `@chrome-console tab=<id>`.
- **Disconnected:** if `tabs_context_mcp` says the extension is not connected, stop and ask the user to reconnect the Claude extension in Chrome.
