# OpenCode Desktop

The command **AgentRef · 引用会话** opens a source picker followed by a
searchable page of local sessions. Selecting a row attaches its context as a
removable quote to the current draft. Escape cancels. Pages contain up to 50
sessions and the next-page option retrieves older results. A changed receiving
session or a missing source cancels the attachment.

This entry targets OpenCode Desktop builds that ship the experimental GUI
plugin API (`@opencode/plugin/gui`, loaded through the `./gui-experimental`
export). The API may change between releases, and this entry has only been
checked against the documented interface with synthetic tests, not a running
Desktop app. For the terminal, use the [TUI plugin](../agentref-tui/README.md).
Hosts without GUI plugins can use the [post-send selection skill](../../shared/README.md).

In the global Desktop `opencode.json(c)`, add the following entry to the
existing `plugins` array. Replace both paths with absolute paths to this
checkout and its AgentRef executable. Use a current checkout installation
whose `agentref context --help` lists `--exact`.

```json
{
  "plugins": [
    {
      "package": "file:///D:/work/agentref/integrations/opencode/agentref-desktop",
      "options": { "command": "D:/work/agentref/.venv/Scripts/agentref.exe" }
    }
  ]
}
```

Open a local session and choose the command in the command palette. The
main process runs AgentRef locally. The selected context enters the Desktop
draft and will be sent to the receiving provider if you submit that draft.
Remove the single plugin entry to roll back.

[OpenCode GUI plugin API](https://opencode.ai/docs/build/plugins/gui/)
