"""Cross-host selector and candidate routing; no personal sessions or models."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agentref.adapters import ClaudeAdapter, CodexAdapter
from agentref.cli import main
from agentref.index import Index
from agentref.mcp import Server
from agentref.sources import SOURCES


class SelectorCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.claude, self.codex = self.root / "claude", self.root / "codex"
        self.claude.mkdir()
        self.codex.mkdir()
        self.add_claude("one")
        (self.codex / "demo.jsonl").write_text(
            '{"type":"session_meta","payload":{"id":"two"}}\n'
            '{"type":"response_item","payload":{"type":"message","role":"user",'
            '"content":[{"type":"input_text","text":"手稿返修"}]}}\n', encoding="utf-8")
        self.index = Index(self.root / "index",
                           [ClaudeAdapter([self.claude]), CodexAdapter([self.codex])])
        self.addCleanup(self.index.close)
        self.index.refresh()
        self.server = Server(self.index)

    def add_claude(self, sid):
        row = dict(type="user", sessionId=sid, timestamp="2026-11-26T01:02:03Z",
                   message={"role": "user", "content": "手稿返修"})
        (self.claude / (sid + ".jsonl")).write_text(json.dumps(row) + "\n", encoding="utf-8")

    def test_empty_keyword_never_reads_a_sole_candidate(self):
        with patch.object(self.index, "read", side_effect=AssertionError("unselected body")):
            for query in ("@claude:", "@CLAUDE：", "  @Claude  :  ", "@claude", "@CLAUDE"):
                with self.subTest(query=query):
                    result = json.loads(self.server.picker({"agent": "claude", "query": query}))
                    self.assertTrue(result["selectionRequired"])
                    self.assertEqual(len(result["sessions"]), 1)
                    self.assertTrue(result["sessions"][0]["ref"].startswith("claude:"))

    def test_bare_cli_selector_requires_a_choice_even_with_a_separator(self):
        args = ["--data-dir", str(self.root / "cli-index"), "--claude-root", str(self.claude)]
        with patch("sys.stdin.isatty", return_value=False), \
             patch.object(Index, "read", side_effect=AssertionError("unselected body")):
            for query in ("@claude:", "@CLAUDE：", " @Claude : "):
                with self.subTest(query=query), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(main([*args, "context", query]), 2)

    def test_known_prefixes_and_chinese_separator_stay_in_the_requested_source(self):
        for name in ("claude", "codex"):
            for prefix in (name, name.upper()):
                for sep in (":", "："):
                    query = f"@{prefix}{sep}手稿"
                    with self.subTest(query=query):
                        rows = self.index.matches(query)
                        self.assertEqual([r["agent"] for r in rows], [name])
                        self.assertEqual(self.index.filter_rows(self.index.sessions(), query), rows)
                        items = self.server.mention_items({"query": query})["items"]
                        self.assertEqual([i["resourceUri"] for i in items],
                                         ["agentref://session/" + rows[0]["ref"]])

    def test_cross_source_or_unknown_prefix_does_not_become_a_wildcard(self):
        for query in ("@OpenCode:手稿", "@wrong:", "unknown:手稿", "@Codex：手稿", "@codex"):
            with self.subTest(query=query):
                self.assertEqual(self.index.matches(query, "claude", limit=1, include_total=True), ([], 0))
                self.assertEqual(self.index.filter_rows(self.index.sessions(), query, "claude"), [])
                self.assertEqual(Server(self.index, agent="claude").mention_items({"query": query})["items"], [])

    def test_scoped_picker_does_not_scan_unrelated_broken_source(self):
        other = self.index.adapters["codex"]
        with patch.object(other, "discoverSessions", side_effect=OSError("unrelated source")) as discover:
            for args in ({"agent": "claude"}, {"query": "@Claude："}):
                choice = json.loads(self.server.picker(args))
                self.assertFalse(choice["indexIncomplete"])
                self.assertEqual(len(choice["sessions"]), 1)
            discover.assert_not_called()

    def test_qualified_lists_and_completions_do_not_scan_other_stores(self):
        other = self.index.adapters["codex"]
        with patch.object(other, "discoverSessions", side_effect=OSError("unrelated source")) as discover:
            for tool in ("sessions", "search_mentions"):
                data = self.server.dispatch("tools/call", {"name": tool, "arguments": {"query": "@CLAUDE："}})
                self.assertNotIn("isError", data)
                self.assertIn("claude:", data["content"][0]["text"])
                self.assertFalse(self.server.refresh_warnings)
            data = self.server.dispatch("completion/complete", {
                "ref": {"type": "ref/resource", "uri": "agentref://session/{session}"},
                "argument": {"name": "session", "value": "@Claude：手稿"}})
            self.assertEqual(data["completion"]["total"], 1)
            self.assertFalse(data["_meta"]["indexIncomplete"])
            discover.assert_not_called()

    def test_same_title_same_minute_has_distinguishable_stable_labels(self):
        self.add_claude("duplicate")
        server = Server(self.index, agent="claude")
        with patch.object(self.index, "read", side_effect=AssertionError("unselected body")):
            items = server.mention_items({"query": "手稿"})["items"]
            self.assertEqual(len(items), 2)
            self.assertEqual(len({i["title"] for i in items}), 2)
            self.assertEqual(len({i["resourceUri"] for i in items}), 2)
            self.assertEqual([i["title"] for i in items],
                             [i["description"] for i in server.dispatch("resources/list", {})["resources"]])
            reversed_items = list(reversed(self.index.sessions("claude")))
            with patch.object(server, "rows", return_value=reversed_items):
                other = server.mention_items({})["items"]
            self.assertEqual({i["resourceUri"]: i["title"] for i in items},
                             {i["resourceUri"]: i["title"] for i in other})

    def test_all_registered_sources_accept_fullwidth_qualified_selectors(self):
        from agentref.sources import normalize_selector
        for source in SOURCES:
            self.assertEqual(normalize_selector("@" + source.upper() + "： 课件:研究"),
                             (source + ":课件:研究", source))
            self.assertEqual(normalize_selector("@" + source.upper() + "："), (source, source))
        self.assertEqual(normalize_selector("材料：草稿"), ("材料：草稿", None))
        self.assertEqual(normalize_selector("D:/work"), ("D:/work", None))
