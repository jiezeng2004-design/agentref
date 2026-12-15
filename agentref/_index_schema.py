"""SQLite connection setup and schema migrations for AgentRef's index."""

import sqlite3

from ._index_metadata import _search_casefold, _session_order_key


_BUSY_TIMEOUT_MS = 10_000


def _configure_index_connection(db):
    db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    # SQLite can decline WAL and return the original mode. If switching modes
    # encounters a lock, keep the existing mode until another connection opens.
    try:
        mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) not in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY,
                sqlite3.SQLITE_IOERR_SHMOPEN, sqlite3.SQLITE_IOERR_SHMMAP,
                sqlite3.SQLITE_IOERR_SHMSIZE, sqlite3.SQLITE_IOERR_SHMLOCK):
            raise
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    if mode == "wal":
        db.execute("PRAGMA synchronous=NORMAL")


class _IndexSchema:
    def _initialize_connection(self):
        self.db.row_factory = sqlite3.Row
        self.db.create_function("agentref_session_order", 3, _session_order_key, deterministic=True)
        self.db.create_function("agentref_search_casefold", 1, _search_casefold, deterministic=True)
        self._session_match_state = [None]

        def session_match_dispatch(*values):
            callback = self._session_match_state[0]
            return int(callback(*values)) if callback is not None else 0

        self.db.create_function("agentref_session_matches", 8, session_match_dispatch)
        with self.db:
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 8:
                self.db.execute("BEGIN IMMEDIATE")
            self._initialize_schema()

    def _initialize_schema(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            ref TEXT PRIMARY KEY, agent TEXT, sessionId TEXT, title TEXT, cwd TEXT,
            createdAt TEXT, updatedAt TEXT, sourcePath TEXT UNIQUE,
            latestAgentState TEXT, mtime INTEGER, size INTEGER, offset INTEGER,
            fingerprint TEXT, warnings INTEGER)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS mention_aliases (
            agent TEXT, alias TEXT, ref TEXT, PRIMARY KEY(agent, alias))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS mention_aliases_alias_ref ON mention_aliases(alias,agent,ref)")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Recheck old cached JSONL diagnostics once, without touching sources.
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent IN ('claude','codex')")
            self.db.execute("PRAGMA user_version=1")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 2:
            # Re-evaluate prior Codex parser warnings once after patch-event
            # support. Healthy rows and other sources keep their metadata cache.
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent='codex' AND warnings>0")
            self.db.execute("PRAGMA user_version=2")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
            # Keep source filtering and recent-order paging in one index. This
            # also migrates existing databases atomically from the old agent-only
            # index without touching indexed session metadata or foreign sources.
            self.db.execute("DROP INDEX IF EXISTS sessions_agent")
            self.db.execute("""CREATE INDEX sessions_agent ON sessions(
                agent, agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC)""")
            self.db.execute("PRAGMA user_version=3")
        else:
            self.db.execute("""CREATE INDEX IF NOT EXISTS sessions_agent ON sessions(
                agent, agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC)""")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 4:
            self.db.execute("CREATE INDEX IF NOT EXISTS sessions_sessionid ON sessions(sessionId)")
            self.db.execute("PRAGMA user_version=4")
        else:
            self.db.execute("CREATE INDEX IF NOT EXISTS sessions_sessionid ON sessions(sessionId)")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 5:
            # Rebuild Claude title precedence, host-filtered fallbacks and known
            # record diagnostics once, including unchanged source files.
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent='claude'")
            self.db.execute("PRAGMA user_version=5")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 6:
            # Keep the sessions row/query contract unchanged. Only provenance,
            # never transcript text, is needed to resume Claude title selection.
            self.db.execute("""CREATE TABLE IF NOT EXISTS claude_title_sources (
                sourcePath TEXT PRIMARY KEY,
                titleSource TEXT CHECK(titleSource IN ('custom','ai','derived')))""")
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent='claude'")
            self.db.execute("PRAGMA user_version=6")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 7:
            # Current Claude/Codex hosts add sideband records that are now known.
            # Recheck only rows whose cached diagnostics may have been caused by them.
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent IN ('claude','codex') AND warnings>0")
            self.db.execute("PRAGMA user_version=7")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 8:
            # Retry cached Codex diagnostics after recognizing configuration updates.
            self.db.execute("UPDATE sessions SET mtime=-1 WHERE agent='codex' AND warnings>0")
            self.db.execute("PRAGMA user_version=8")
