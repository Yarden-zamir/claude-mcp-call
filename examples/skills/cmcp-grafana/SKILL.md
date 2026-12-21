---
name: cmcp-grafana
description: "Query Grafana dashboards, Prometheus, Loki, Tempo, alerts and incidents via the cmcp CLI. Skip when a direct local Grafana MCP is already connected in this harness."
license: MIT
---

# cmcp-grafana

Call Grafana through `cmcp` using server slug `grafana` (check `cmcp ls`; pass `--profile <name>` if needed).

- **Discover once:** `cmcp tools grafana --params --read-only` prints compact read signatures; drop `--read-only` only when asked to modify dashboards, silences, routing or incidents.
- **Read & filter:** `cmcp --read-only grafana <tool> key=val ...` and pipe large log or metric responses through `jq` or `rg` in the shell rather than dumping raw JSON into context.
- **Watch ($0):** `cmcp watch @grafana-alert-groups` or `cmcp watch @grafana-incidents`.
- **Writes & auth:** never alter dashboards, alert rules, silences or incidents unless asked. On `needs-auth` or `failed`, report the command from `cmcp ls` and stop.
