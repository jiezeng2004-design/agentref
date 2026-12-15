"""Exercise AgentRef through CLI and stdio MCP with isolated synthetic stores only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from check_scale import REPO, LATEST, RECENT, create_sources, hashes
from agentref.sources import SOURCES


def require(condition, stage):
    if not condition:
        raise RuntimeError(stage)


def exercise(agent, compressed=False):
    with tempfile.TemporaryDirectory(prefix="agentref-compat-") as d:
        root = Path(d).resolve()
        source = root / "source"
        create_sources(agent, source, count=1, turns=2, width=32, dsh_compressed=compressed)
        before = hashes(source)
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG")}
        env.update(HOME=d, USERPROFILE=d, AGENTREF_HOME=str(root / "index"),
                   PYTHONNOUSERSITE="1", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        base = [sys.executable, "-B", "-m", "agentref", "--data-dir", str(root / "index"),
                f"--{agent}-root", str(source)]

        def run(*args, stdin="", rc=0):
            proc = subprocess.run([*base, *args], input=stdin, capture_output=True,
                                  encoding="utf-8", timeout=30, env=env, cwd=REPO)
            require(proc.returncode == rc, f"{args[0]} exit {proc.returncode}")
            require("PRIVATE_REASONING_SENTINEL" not in proc.stdout, "private marker")
            return proc.stdout

        def rpc(*batch):
            messages = [{"jsonrpc": "2.0", "id": 0, "method": "initialize",
                         "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}]
            messages += [{"jsonrpc": "2.0", "id": i, "method": method, "params": params}
                         for i, (method, params) in enumerate(batch, 1)]
            incoming = run("mcp", "--agent", agent,
                           stdin="".join(json.dumps(m) + "\n" for m in messages))
            replies = {r["id"]: r for r in map(json.loads, incoming.splitlines())}
            require(all("result" in replies[i] and not replies[i]["result"].get("isError")
                        for i in range(len(batch) + 1)), "MCP reply")
            return [replies[i]["result"] for i in range(1, len(batch) + 1)]

        def tool(name, **arguments):
            return ("tools/call", {"name": name, "arguments": arguments})

        selector = "@" + agent.upper() + "："
        listing = json.loads(run("sessions", "--page-json", "--query", selector))
        require(not listing["indexIncomplete"] and len(listing["sessions"]) == 1, "CLI list")
        row = listing["sessions"][0]
        ref = row["ref"]
        require(row["agent"] == agent and ref.startswith(agent + ":"), "provider")
        bare = run("context", selector, rc=2)
        menu, choice, completion = rpc(
            tool("search_mentions", query=selector), tool("pick_session", query=selector),
            ("completion/complete", {"ref": {"type": "ref/resource", "uri": "agentref://session/{session}"},
                                     "argument": {"name": "session", "value": selector}}))
        items = menu["structuredContent"]["items"]
        uri = "agentref://session/" + ref
        require(len(items) == 1 and items[0]["resourceUri"] == uri, "mention link")
        selection = json.loads(choice["content"][0]["text"])
        require(selection["selectionRequired"] and selection["sessions"][0]["ref"] == ref,
                "explicit selection")
        metadata = json.dumps([listing, bare, menu, choice, completion])
        require(LATEST not in metadata and RECENT not in metadata, "metadata contains body")
        aliases = completion["completion"]["values"]
        require(len(aliases) == 1, "completion alias")
        # Explicitly select the only synthetic fixture using its previously returned ref.
        cli = run("context", "--exact", ref)
        direct, alias, via_tool = rpc(
            ("resources/read", {"uri": uri}),
            ("resources/read", {"uri": "agentref://session/" + aliases[0]}),
            tool("context", ref=ref))
        texts = [cli, direct["contents"][0]["text"], alias["contents"][0]["text"],
                 via_tool["content"][0]["text"]]
        require(all(LATEST in t and RECENT in t for t in texts), "selected evidence")
        require(len({t.strip() for t in texts}) == 1, "different selected content")
        require(before == hashes(source), "source changed")
        layout = ("jsonl.zstd" if compressed else "jsonl") if agent == "dsh" else SOURCES[agent].format
        return {"source": agent, "format": layout,
                "passed": True, "cliListed": True, "mcpMentionListed": True,
                "emptyKeywordRequiredChoice": True, "cliExactRead": True,
                "mcpResourceRead": True, "mcpCompletionAliasRead": True,
                "mcpToolContextRead": True, "sameEvidence": True, "sourceHashesUnchanged": True}


def main():
    results = []
    for agent, compressed in [(a, False) for a in SOURCES] + [("dsh", True)]:
        try:
            results.append(exercise(agent, compressed))
        except Exception as exc:
            results.append({"source": agent, "compressed": compressed, "passed": False,
                            "error": str(exc) if type(exc) is RuntimeError else type(exc).__name__})
    print(json.dumps({"synthetic": True, "installedHostTested": False,
                      "modelCalled": False, "checks": results}, indent=2))
    return int(not all(r["passed"] for r in results))


if __name__ == "__main__":
    sys.exit(main())
