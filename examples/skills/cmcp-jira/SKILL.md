---
name: cmcp-jira
description: "Read, search, comment on, create, transition or watch Jira issues and Atlassian resources through the Atlassian MCP server via the cmcp CLI."
license: MIT
---

# cmcp-jira

Call Jira through `cmcp` using server slug `atlassian` (check `cmcp ls`; pass `--profile <name>` when multiple accounts exist).

- **Discover once:** `cmcp tools atlassian --params --read-only` prints compact read signatures (camelCase reads such as `getAccessibleAtlassianResources`, `searchJiraIssuesUsingJql` and `getJiraIssue` pass `--read-only`); drop `--read-only` only when asked to write.
- **Cloud ID first:** when a tool requires `cloudId`, fetch it once with `cmcp --read-only atlassian getAccessibleAtlassianResources` and reuse the matching site `id`.
- **Read:** `cmcp --read-only atlassian searchJiraIssuesUsingJql cloudId=<id> jql='...'` or `cmcp --read-only atlassian getJiraIssue cloudId=<id> issueIdOrKey=PROJ-123`.
- **Watch ($0):** `cmcp watch @jira-issues jql='...'` or `cmcp watch @jira-comments jql='...'` (pass `cloud_id=<id>` if multiple sites exist).
- **Writes & auth:** do not create, edit, comment on or transition issues unless asked. On `needs-auth`, report the `claude mcp login ...` command from `cmcp ls` and stop.
