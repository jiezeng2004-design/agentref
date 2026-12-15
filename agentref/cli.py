import argparse
import json
import sys
import sqlite3
from pathlib import Path
from . import __version__
from .adapters import ClaudeAdapter, CodexAdapter
from .adapters.registry import ADAPTERS
from .index import Index, default_adapters
from .handoff import build_context
from .sources import normalize_selector, supported_formats


def display(rows, stream=sys.stdout):
    for n, row in enumerate(rows, 1):
        # Escape control characters from untrusted titles/paths before terminal rendering.
        label = f"{row['agent']} | {row['title']}\n   {row['cwd']} | {row['updatedAt']} | {row['latestAgentState']}"
        label = "".join(c if c in "\n" or ord(c) >= 32 and ord(c) != 127 else "?" for c in label)
        print(f"{n}. {label}", file=stream)


def select(rows, require_selection=False):
    if not rows:
        raise ValueError("No matching sessions. Run sessions or doctor.")
    if len(rows) == 1 and not require_selection:
        return rows[0]
    display(rows, sys.stderr)
    if not sys.stdin.isatty():
        raise ValueError("Ambiguous reference or incomplete index; interactive picker required, or use an exact ref from sessions --json.")
    choice = input("Choose session number (blank cancels): ").strip()
    if not choice:
        raise ValueError("Selection cancelled")
    if not choice.isdigit() or not 1 <= int(choice) <= len(rows):
        raise ValueError("Invalid selection")
    return rows[int(choice) - 1]


def main(argv=None):
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="agentref", description="Reference sessions across AI coding agents. Local-only; foreign sessions read-only.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-dir", type=Path)
    for name in ADAPTERS:
        parser.add_argument("--" + name + "-root", type=Path, help="Explicit session storage root; disables unspecified personal roots")
    sub = parser.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("sessions")
    ls.add_argument("--agent", choices=list(ADAPTERS))
    output = ls.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--page-json", action="store_true", help="Return a bounded metadata page with nextOffset and index status")
    ls.add_argument("--query", default="", help="Filter sessions before serializing results")
    ls.add_argument("--limit", type=int, help="Maximum number of sessions to return (1..500)")
    ls.add_argument("--offset", type=int, default=0, help="Skip this many matching sessions")
    for command in ("inspect", "context", "pick"):
        p = sub.add_parser(command)
        p.add_argument("session", nargs="?", default="")
        p.add_argument("--agent", choices=list(ADAPTERS))
        p.add_argument("--workspace", type=Path, help="Explicitly authorize read-only inspection of this workspace")
        if command == "context":
            p.add_argument("--exact", action="store_true", help="Read only the previously selected exact ref")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--clients", action="store_true", help="Check client executables without opening a session index")
    doctor.add_argument("--codex-desktop-bin", type=Path, help="Desktop-bundled Codex executable for --clients")
    sub.add_parser("agent-menu", help="Unified @ganetref agent entry picker; no session indexing")
    mcp = sub.add_parser("mcp")
    mcp.add_argument("--workspace", type=Path)
    mcp.add_argument("--agent", choices=list(ADAPTERS))
    mcp.add_argument("--native-picker", action="store_true", help="Opt in to MCP forms only on a verified compatible host")
    mcp.add_argument("--template-menu", action="store_true", help="Use ordered dynamic resource completion in Claude instead of its fuzzy-ranked static list")
    mcp.add_argument("--allow-workspace-root", action="append", default=[], type=Path)
    args = parser.parse_args(argv)
    if args.command == "doctor":
        if args.codex_desktop_bin and not args.clients:
            parser.error("--codex-desktop-bin requires --clients")
        if args.clients:
            from .clients import client_report
            print(json.dumps(client_report(args.codex_desktop_bin), ensure_ascii=False, indent=2))
            return 0
    if args.command == "sessions":
        if args.limit is not None and not 1 <= args.limit <= 500:
            parser.error("sessions --limit must be between 1 and 500")
        if not 0 <= args.offset <= 1_000_000:
            parser.error("sessions --offset must be between 0 and 1000000")
        if len(args.query) > 120:
            parser.error("sessions --query must be at most 120 characters")
    if args.command == "agent-menu":
        from .agent_menu import AgentMenuServer
        AgentMenuServer().serve()
        return 0
    defaults = {a.agent: a for a in default_adapters()}
    # Supplying fixture roots disables unspecified personal roots.
    roots = {name: getattr(args, name + "_root") for name in ADAPTERS}
    if any(roots.values()):
        defaults = {name: ADAPTERS[name]([root]) for name, root in roots.items() if root}
    # Explicit source filters apply before indexing, not just to displayed rows.
    if getattr(args, "agent", None):
        defaults = {name: adapter for name, adapter in defaults.items() if name == args.agent}
    index = None
    try:
        if args.command in ("inspect", "context", "pick", "sessions"):
            selector = args.query if args.command == "sessions" else args.session.strip().lstrip("@").strip()
            query, source = normalize_selector(selector)
            if args.command != "sessions" and source and args.agent and source != args.agent:
                raise ValueError("Reference source conflicts with --agent; select a matching source.")
            if source:
                # A qualified request has no reason to scan other agents' histories.
                defaults = {name: a for name, a in defaults.items() if name == source}
        index = Index(args.data_dir, list(defaults.values()))
        if args.command == "mcp":
            from .mcp import Server
            Server(index, args.workspace, args.agent, args.allow_workspace_root, args.native_picker, args.template_menu).serve()
            return 0
        stats = index.refresh()
        warnings = list(dict.fromkeys(stats.get("errors", [])))
        if warnings and args.command != "doctor" and not getattr(args, "page_json", False):
            print("agentref: index incomplete; visible matches may be stale or partial. " + "; ".join(warnings), file=sys.stderr)
        if args.command == "doctor":
            from .parser import read_jsonl
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                probe = Path(td) / "probe.jsonl"
                probe.write_bytes(b'{"type":"probe"}\n{"partial":')
                records, _, warnings = read_jsonl(probe)
            result = {"version": __version__, "roots": {name: [{"path": str(p), "exists": p.is_dir()} for p in a.roots] for name, a in defaults.items()}, "database": index.db.execute("PRAGMA quick_check").fetchone()[0], "parser": "ok" if len(records) == 1 and warnings else "failed", "supportedFormats": supported_formats(), "refresh": stats}
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "sessions":
            page_size = (args.limit or 50) if args.page_json else None
            limit = page_size + 1 if page_size is not None else args.limit
            if args.query:
                rows = index.matches(args.query, args.agent, limit=limit, offset=args.offset)
            else:
                rows = index.sessions(args.agent, limit=limit, offset=args.offset)
            if args.page_json:
                fields = ("ref", "agent", "title", "cwd", "updatedAt", "latestAgentState")
                pagination = {"offset": args.offset, "limit": page_size, "hasMore": len(rows) > page_size}
                if pagination["hasMore"]:
                    pagination["nextOffset"] = args.offset + page_size
                result = {"sessions": [{key: row[key] for key in fields} for row in rows[:page_size]],
                          "pagination": pagination, "indexIncomplete": bool(warnings)}
                print(json.dumps(result, ensure_ascii=False))
            elif args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                display(rows)
        else:
            if getattr(args, "exact", False):
                # Exact mode accepts only a literal ref, not a normalized alias.
                query = args.session.strip().lstrip("@").strip()
                row = index.db.execute("SELECT * FROM sessions WHERE ref=?", (query,)).fetchone()
                if row is None or row["agent"] not in defaults:
                    raise ValueError("Selected session is no longer available")
                rows = [dict(row)]
            else:
                rows = index.matches(query, args.agent) if query else index.sessions(args.agent)
            exact_ref = len(rows) == 1 and query == rows[0]["ref"]
            # A source name or empty query opens a picker, even with one candidate.
            bare_source = not query or query in defaults
            row = select(rows, require_selection=bare_source or (bool(warnings) and not exact_ref))
            session = index.read(row)
            session.parseWarnings.extend("index refresh incomplete: " + warning for warning in warnings)
            if args.command == "inspect":
                print(session.to_json())
            else:
                print(build_context(session, args.workspace))
        return 0
    except (ValueError, OSError, sqlite3.Error, KeyboardInterrupt) as exc:
        print("agentref: " + str(exc), file=sys.stderr)
        return 2
    finally:
        if index:
            index.close()
