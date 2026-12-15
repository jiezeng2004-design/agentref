"""Bare CLI references list candidates but never select a transcript implicitly."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentref.cli import main
from agentref.index import Index
from agentref.adapters.claude import ClaudeAdapter
from agentref.adapters.codex import CodexAdapter


class CliSelectionBoundaryTests(unittest.TestCase):
    def test_page_json_filters_before_paging_and_returns_only_candidate_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "claude"
            source.mkdir()
            for name, title in (("first", "Match One"), ("second", "Match Two"), ("other", "Unrelated")):
                record = {"type": "user", "sessionId": name, "message": {"content": title}}
                (source / (name + ".jsonl")).write_text(json.dumps(record) + "\n", encoding="utf-8")
            (source / "bad.jsonl").write_bytes(b'{"incomplete":')
            args = ["--data-dir", str(root / "index"), "--claude-root", str(source),
                    "sessions", "--agent", "claude", "--page-json", "--query", "Match", "--limit", "1"]
            pages = []
            with patch.object(Index, "read", side_effect=AssertionError("unselected transcript read")):
                for offset in (0, 1):
                    with patch("sys.stdout", io.StringIO()) as output:
                        self.assertEqual(main(args + ["--offset", str(offset)]), 0)
                        pages.append(json.loads(output.getvalue()))
            self.assertEqual({page["sessions"][0]["title"] for page in pages}, {"Match One", "Match Two"})
            self.assertEqual(set(pages[0]["sessions"][0]),
                             {"ref", "agent", "title", "cwd", "updatedAt", "latestAgentState"})
            self.assertEqual(pages[0]["pagination"], {"offset": 0, "limit": 1, "hasMore": True, "nextOffset": 1})
            self.assertEqual(pages[1]["pagination"], {"offset": 1, "limit": 1, "hasMore": False})
            self.assertTrue(all(page["indexIncomplete"] for page in pages))

    def test_clients_check_bypasses_session_index(self):
        with patch("agentref.cli.Index", side_effect=AssertionError("opened an index")), \
             patch("agentref.clients.client_report", return_value={"fixture": True}) as report, \
             patch("sys.stdout", io.StringIO()) as output:
            self.assertEqual(main(["doctor", "--clients", "--codex-desktop-bin", "fixture"]), 0)
            report.assert_called_once_with(Path("fixture"))
            self.assertEqual(json.loads(output.getvalue()), {"fixture": True})

    def test_exact_context_rejects_single_alias_after_selected_session_disappears(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "claude"
            source.mkdir()
            (source / "sample.jsonl").write_text(
                '{"type":"user","sessionId":"other-session","message":{"content":"missing-session"}}\n',
                encoding="utf-8")
            args = ["--data-dir", str(root / "idx"), "--claude-root", str(source)]
            with patch("sys.stdout", io.StringIO()) as listing:
                self.assertEqual(main(args + ["sessions", "--agent", "claude", "--json"]), 0)
            ref = json.loads(listing.getvalue())[0]["ref"]
            with patch("sys.stdout", io.StringIO()) as output, patch("sys.stderr", io.StringIO()) as error:
                # Without --exact this alias would fuzzy-match the session titled "missing-session".
                self.assertEqual(main(args + ["context", "claude:missing-session", "--exact"]), 2)
                self.assertIn("no longer available", error.getvalue())
                self.assertEqual(main(args + ["context", ref, "--exact"]), 0)
                self.assertIn("missing-session", output.getvalue())

    def test_conflicting_source_filter_cannot_resolve_to_another_agents_alias(self):
        for command in ("pick", "context", "inspect"):
            for query in ("codex", "@codex:shared-title"):
                with self.subTest(command=command, query=query), \
                     patch("agentref.cli.default_adapters", return_value=[]), \
                     patch("agentref.cli.Index", side_effect=AssertionError("conflicting source indexed")), \
                     patch("sys.stdout", io.StringIO()) as output, \
                     patch("sys.stderr", io.StringIO()) as error:
                    self.assertEqual(main([command, query, "--agent", "claude"]), 2)
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn("conflicts with --agent", error.getvalue())

    def test_filtered_listing_never_discovers_other_sources_or_removes_their_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            claude = root / "claude"
            codex = root / "codex"
            claude.mkdir()
            codex.mkdir()
            (claude / "sample.jsonl").write_text(
                '{"type":"user","sessionId":"sample","message":{"content":"Synthetic task"}}\n',
                encoding="utf-8")
            (codex / "sample.jsonl").write_text(
                '{"type":"session_meta","payload":{"id":"codex-sample","cwd":"/synthetic"}}\n',
                encoding="utf-8")
            adapters = [ClaudeAdapter([claude]), CodexAdapter([codex])]
            index = Index(root / "index", adapters)
            try:
                index.refresh()
                before = index.sessions("codex")
                self.assertEqual(len(before), 1)
            finally:
                index.close()
            with patch("agentref.cli.default_adapters", return_value=adapters), \
                 patch.object(adapters[1], "discoverSessions", side_effect=AssertionError("unrelated source scan")), \
                 patch.object(Index, "read", side_effect=AssertionError("unselected context read")), \
                 patch("sys.stdout", io.StringIO()) as output:
                self.assertEqual(main(["--data-dir", str(root / "index"), "sessions", "--agent", "claude", "--json"]), 0)
                self.assertEqual([row["agent"] for row in json.loads(output.getvalue())], ["claude"])
            index = Index(root / "index", adapters)
            try:
                self.assertEqual(index.sessions("codex"), before)
            finally:
                index.close()

    def test_single_candidate_requires_selection_for_bare_references(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'source'
            source.mkdir()
            (source / 'demo.jsonl').write_text(
                '{"type":"user","sessionId":"demo","message":{"content":"Unique synthetic task"}}\n',
                encoding='utf-8')
            for command in ('pick', 'context', 'inspect'):
                for query in ('', 'claude', '@claude', '  '):
                    with self.subTest(command=command, query=query), \
                         patch('sys.stdout', io.StringIO()) as output, \
                         patch('sys.stderr', io.StringIO()), \
                         patch('sys.stdin.isatty', return_value=False), \
                         patch.object(Index, 'read', side_effect=AssertionError('unselected transcript read')):
                        result = main(['--data-dir', str(root / 'index'), '--claude-root', str(source), command, query])
                        self.assertEqual(result, 2)
                        self.assertEqual(output.getvalue(), '')

    def test_single_candidate_can_be_cancelled_or_explicitly_selected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'source'
            source.mkdir()
            (source / 'demo.jsonl').write_text(
                '{"type":"user","sessionId":"demo","message":{"content":"Unique synthetic task"}}\n', encoding='utf-8')
            args = ['--data-dir', str(root / 'index'), '--claude-root', str(source), 'pick', 'claude']
            with patch('sys.stdin.isatty', return_value=True), patch('sys.stderr', io.StringIO()):
                with patch('builtins.input', return_value=''), patch('sys.stdout', io.StringIO()) as output, \
                     patch.object(Index, 'read', side_effect=AssertionError('cancelled transcript read')):
                    self.assertEqual(main(args), 2)
                    self.assertEqual(output.getvalue(), '')
                with patch('builtins.input', return_value='1'), patch('sys.stdout', io.StringIO()) as output:
                    self.assertEqual(main(args), 0)
                    self.assertIn('Unique synthetic task', output.getvalue())
