import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agentref.adapters import CodexAdapter
from agentref.index import Index, _configure_index_connection


def write_session(sources, session_id):
    records = [
        {"type": "session_meta", "payload": {"id": session_id}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
          "content": [{"type": "input_text", "text": "Shared concurrency fixture"}]}},
    ]
    (sources / (session_id + ".jsonl")).write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def wait_for(paths):
    deadline = time.monotonic() + 5
    while not all(path.exists() for path in paths):
        if time.monotonic() >= deadline:
            raise TimeoutError("concurrency fixture did not reach its next checkpoint")
        time.sleep(0.01)


def refresh_and_query(root, number):
    sources = root / "sessions"
    with closing(Index(root / "index", [CodexAdapter([sources])])) as index:
        (root / f"ready-{number}").touch()
        wait_for([root / "start-read"])
        # Shorten only this diagnostic read's timeout. The writer holds the
        # lock until the parents receive every read result.
        index.db.execute("PRAGMA busy_timeout=250")
        try:
            read = [row["sessionId"] for row in index.matches("concurrency", limit=10)]
        except sqlite3.OperationalError as exc:
            read = str(exc)
        finally:
            index.db.execute("PRAGMA busy_timeout=10000")
        (root / f"read-{number}.json").write_text(json.dumps(read), encoding="utf-8")
        (root / f"read-done-{number}").touch()
        wait_for([root / "start-refresh"])
        errors = []
        for _ in range(3):
            errors.extend(index.refresh()["errors"])
            rows = index.matches("concurrency", limit=10)
        print(json.dumps([errors, sorted(row["sessionId"] for row in rows)]))


class IndexConcurrencyTests(unittest.TestCase):
    def test_declined_wal_keeps_rollback_mode_and_durability(self):
        class RollbackConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "PRAGMA journal_mode=WAL":
                    sql = "PRAGMA journal_mode"
                return super().execute(sql, parameters)

        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(
                Path(directory) / "index.sqlite3", factory=RollbackConnection)) as db:
            initial_sync = db.execute("PRAGMA synchronous").fetchone()[0]
            _configure_index_connection(db)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], initial_sync)
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 10_000)
            db.execute("CREATE TABLE fixture (value TEXT)")

    def test_refresh_scans_before_opening_write_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = root / "sessions"
            sources.mkdir()
            write_session(sources, "first")
            write_session(sources, "second")
            adapter = CodexAdapter([sources])
            with closing(Index(root / "index", [adapter])) as index:
                scan = adapter.scanSessionIncrementally

                def scan_without_write_lock(*args, **kwargs):
                    self.assertFalse(index.db.in_transaction)
                    return scan(*args, **kwargs)

                with patch.object(adapter, "scanSessionIncrementally", side_effect=scan_without_write_lock):
                    self.assertEqual(index.refresh()["changed"], 2)

    def test_readers_and_refreshers_share_one_index(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, sources = root / "index", root / "sessions"
            sources.mkdir()
            write_session(sources, "committed")
            with closing(Index(home, [CodexAdapter([sources])])) as writer:
                self.assertEqual(writer.db.execute("PRAGMA synchronous").fetchone()[0], 1)
                self.assertEqual(writer.refresh()["errors"], [])
                workers = []

                try:
                    for number in range(4):
                        workers.append(subprocess.Popen([
                            sys.executable, "-c",
                            "import sys, runpy; from pathlib import Path; "
                            "runpy.run_path(sys.argv[1])['refresh_and_query'](Path(sys.argv[2]), sys.argv[3])",
                            str(Path(__file__).resolve()), str(root), str(number),
                        ], cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, text=True))
                    wait_for([root / f"ready-{number}" for number in range(len(workers))])
                    # Hold the exclusive lock a rollback writer needs to commit.
                    # WAL readers should still see the last committed metadata.
                    with writer.db:
                        writer.db.execute("BEGIN EXCLUSIVE")
                        writer.db.execute("UPDATE sessions SET title='uncommitted'")
                        (root / "start-read").touch()
                        wait_for([root / f"read-done-{number}" for number in range(len(workers))])
                        writer.db.rollback()
                    write_session(sources, "new")
                    (root / "start-refresh").touch()
                    for process in workers:
                        output, _ = process.communicate(timeout=15)
                        self.assertEqual(process.returncode, 0)
                        self.assertEqual(json.loads(output), [[], ["committed", "new"]])
                    reads = [json.loads((root / f"read-{number}.json").read_text(encoding="utf-8"))
                             for number in range(len(workers))]
                    self.assertEqual(reads, [["committed"]] * len(workers))
                finally:
                    for process in workers:
                        if process.poll() is None:
                            process.kill()
                        process.communicate(timeout=5)
