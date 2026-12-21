---
name: cmcp
description: "Call or watch MCP servers, claude.ai connectors, resources, WebFetch and logged-in Chrome via the cmcp CLI at zero model tokens. Use for connections kept in a separate cmcp profile, across non-Claude agents, or for zero-LLM watches."
license: MIT
---

# cmcp

Use `cmcp` for servers connected through your `cmcp` Claude Code profile, or when avoiding native MCP schema bloat. Prefer a dedicated per-service skill when installed.

- **Discover:** `cmcp ls` lists servers, profiles and login fixes; `cmcp tools <srv> --params --read-only` prints compact read-only signatures in one call (omit `--read-only` only when asked to write); use `cmcp help <srv> <tool>` only for unfamiliar fields.
- **Call:** default to `--read-only` for reads: `cmcp --read-only <srv> <tool> key=val num=10 flag:=true items:='["a"]' body=@file.txt` (or JSON / `-` stdin). Useful flags: `--profile <name|dir>`, `--json`, `--save-images DIR`.
- **Extras:** `cmcp resources [srv]`, `cmcp resource <srv> <uri>`, `cmcp builtin WebFetch url=<url> prompt=raw`, `cmcp batch` (JSONL), `cmcp watch @<recipe> ...`, `cmcp mcp --only <srvs> --read-only`.
- **Writes:** drop `--read-only` only when the user asks to create, send, edit or delete.
- **Auth & daemon:** on `needs-auth`, report the exact `claude mcp login ...` command from `cmcp ls` and stop. Omit `--no-daemon` unless isolating a call.
