# Claude Code CLI and Desktop

This machine's user scope and Store Desktop configuration are already configured.
Actual Claude CLI @codex dynamic completion and selection were observed. See
[local setup](../../LOCAL_SETUP.md) for current login/provider limitations.

Install AgentRef in a dedicated venv first. Replace absolute paths in these
examples. Registration is a user action; AgentRef never edits host settings.

CLI, project-scoped:

```sh
claude mcp add --scope project codex -- /absolute/agentref/.venv/bin/agentref mcp --agent codex --template-menu --workspace /absolute/project
```

Windows executable: `C:\path\agentref\.venv\Scripts\agentref.exe`.
Or merge the example server entry into the project's `.mcp.json`.

Type `@codex`, select the diamond `codex:agentref://session/` template, then Tab.
The input menu now shows date/title abbreviations newest first. Arrow keys and
Tab select and insert a concrete reference. Typing `@codex:agentref://session/`
directly opens the same completion. This occurs before sending a prompt.
The first-level search also contains ordinary matching files. Claude currently
shows up to 15 completions; type a title keyword to narrow the list. Short tokens
resolve uniquely to an exact indexed ref, so later title/rank changes cannot
redirect an inserted reference. The older exact resource URI still works.
The `--template-menu` flag avoids Claude's ordinary fuzzy re-ranking of static
resources, which does not preserve chronological order. If completion is
not supported by the host, ask Claude to call AgentRef `sessions` with agent `codex`, present
titles/workspaces/times/states, wait for a selection, then call `context`.
The CLI fallback is `agentref pick codex --workspace /absolute/project`.

Desktop local Code tab shares `.mcp.json` / user MCP settings per official docs.
For Desktop chat, merge the same mcpServers entry into its MCP configuration.
This integration reads Claude Code local JSONL, not Desktop chat history.
Project workspace is fixed at MCP startup, preventing transcript-driven path reads.

### Claude Desktop Code tab: no `@codex` menu

The Desktop Code tab composer builds its `@` menu from project files and open
windows only. It does not request MCP resources, resource templates or
completions, so typing `@codex` there never lists sessions, with or without
`--template-menu`. This was established from the Desktop 6.28899.6.0 bundle,
not by observing the menu.

In the Desktop Code tab, **send** `@codex` or
`@codex:登录修复 | 接着补测试` as a message. With the
[receiving-host skill](../shared/README.md) installed in
`~/.claude/skills/agentref-session-reference`, Claude offers up to four recent
sessions from the `codex` MCP server as clickable choices (title, workspace,
update time). Click one to read only that session; type a keyword or "更多"
under Other to filter or page. Hosts without a choice tool get a numbered list.
Start a new session after installing or updating AgentRef so it loads the
current server. The typed `@codex` menu described above remains for the
`claude` terminal CLI.

For all six sources in the in-chat picker, register the shared MCP alongside
existing source-specific registrations:

```powershell
claude mcp add --scope user agentref -- 'D:\path\agentref\.venv\Scripts\agentref.exe' mcp --template-menu
```

Use the actual AgentRef executable. This entry lists and reads sessions. When
the user asks to continue in the current project, the shared skill can pass
that explicit project directory to the local CLI for workspace reconciliation.
`claude mcp get agentref` checks the connection. To remove this entry alone,
use `claude mcp remove --scope user agentref`.

No UserPromptSubmit hook is installed: it cannot create a native autocomplete
menu and would intercept all prompts unnecessarily. No session is resumed.

Rollback: remove only the server entry you added, then restart that host.
