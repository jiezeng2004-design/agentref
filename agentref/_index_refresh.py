"""Discover and ingest session metadata into the local index."""

import hashlib
import sqlite3
from bisect import bisect_left

from ._index_metadata import _alias_identity_changed, _search_document_changed
from .core import SessionIR


def fingerprint(path, end):
    with path.open("rb") as f:
        head = f.read(min(end, 4096))
        f.seek(max(0, end - 4096))
        tail = f.read(min(end, 4096))
    return hashlib.sha256(head + tail).hexdigest()


class _IndexRefresh:
    def refresh(self, agent=None):
        if agent is not None and agent not in self.adapters:
            raise ValueError("unknown session source")
        enabled = list(self.adapters) if agent is None else [agent]
        stats = {"files": 0, "changed": 0, "bytesRead": 0, "errors": []}
        search_document_changed = False
        seen = set()
        updates = []
        data_version = self.db.execute("PRAGMA data_version").fetchone()[0]
        alias_changed_refs = {}
        alias_deleted_refs = {}
        alias_cache_baseline = {
            agents: self._mention_alias_inventory_signature(agents)
            for agents in self._mention_alias_inventory_cache
        }
        for agent in enabled:
            adapter = self.adapters[agent]
            if adapter.index_mode == "snapshot":
                snapshot_paths = set()
                existing_snapshot_rows = [None]
                existing_source_paths = [None]
                def old_snapshot_row(source_path):
                    if existing_snapshot_rows[0] is None:
                        existing_snapshot_rows[0] = {
                            row["sourcePath"]: row for row in self.db.execute(
                                "SELECT * FROM sessions WHERE agent=?", (agent,))
                        }
                        if existing_source_paths[0] is None:
                            existing_source_paths[0] = tuple(sorted(existing_snapshot_rows[0]))
                    return existing_snapshot_rows[0].get(source_path)

                def current_source_paths(path_text):
                    if existing_source_paths[0] is None:
                        existing_source_paths[0] = tuple(row[0] for row in self.db.execute(
                            "SELECT sourcePath FROM sessions WHERE agent=? ORDER BY sourcePath", (agent,)))
                    paths = existing_source_paths[0]
                    current = []
                    exact = bisect_left(paths, path_text)
                    if exact < len(paths) and paths[exact] == path_text:
                        current.append(path_text)
                    prefix = path_text + "::"
                    position = bisect_left(paths, prefix)
                    while position < len(paths) and paths[position].startswith(prefix):
                        current.append(paths[position])
                        position += 1
                    return tuple(current)

                def reuse_metadata(path, signature, scanned, source_paths=()):
                    path_text = str(path)
                    key = (agent, path_text)
                    snapshot_paths.add(key)
                    if scanned:
                        self._snapshot_metadata_cache[key] = (signature, tuple(sorted(source_paths)))
                        return False
                    cached = self._snapshot_metadata_cache.get(key)
                    if cached is None or cached[0] != signature:
                        return False
                    current_paths = current_source_paths(path_text)
                    if current_paths != cached[1]:
                        self._snapshot_metadata_cache.pop(key, None)
                        return False
                    seen.update(current_paths)
                    stats["files"] += len(cached[1])
                    return True

                try:
                    previous_reuse = getattr(adapter, "metadata_reuse", None)
                    if (hasattr(adapter, "metadata_reuse")
                            and getattr(adapter, "metadata_cache_enabled", False)):
                        adapter.metadata_reuse = reuse_metadata
                    try:
                        for s in adapter.scan_metadata():
                            seen.add(s.sourcePath)
                            ref = agent + ":" + hashlib.sha256(s.sourcePath.encode()).hexdigest()[:16]
                            values = (ref, agent, s.sessionId, s.title or "未命名会话", s.cwd, s.createdAt,
                                      s.updatedAt, s.sourcePath, s.latestAgentState, 0, 0, 0, "snapshot",
                                      len(s.parseWarnings))
                            old = old_snapshot_row(s.sourcePath)
                            if _alias_identity_changed(old, {
                                    "ref": ref, "agent": agent, "sessionId": s.sessionId,
                                    "title": s.title or "未命名会话", "cwd": s.cwd,
                                    "createdAt": s.createdAt, "sourcePath": s.sourcePath}):
                                alias_changed_refs.setdefault(agent, set()).add(ref)
                                if old is not None and old["ref"] != ref:
                                    alias_deleted_refs.setdefault(agent, set()).add(old["ref"])
                            if old is None or tuple(old) != values:
                                if _search_document_changed(old, values):
                                    search_document_changed = True
                                    self._mark_search_fts_dirty()
                                updates.append((old, values, None))
                                existing_snapshot_rows[0][s.sourcePath] = values
                                stats["changed"] += 1
                            stats["files"] += 1
                    finally:
                        if (hasattr(adapter, "metadata_reuse")
                                and getattr(adapter, "metadata_cache_enabled", False)):
                            adapter.metadata_reuse = previous_reuse
                    if adapter.scan_errors:
                        stats["errors"].extend(adapter.scan_errors)
                        seen.update(r[0] for r in self.db.execute("SELECT sourcePath FROM sessions WHERE agent=?", (agent,)))
                    if not adapter.scan_errors:
                        for key in [key for key in self._snapshot_metadata_cache
                                    if key[0] == agent and key not in snapshot_paths]:
                            self._snapshot_metadata_cache.pop(key, None)
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    stats["errors"].append(agent + ": metadata unavailable or unsupported")
                    # A transient source failure must not delete previously indexed sessions.
                    seen.update(r[0] for r in self.db.execute("SELECT sourcePath FROM sessions WHERE agent=?", (agent,)))
                continue
            try:
                paths = list(adapter.discoverSessions())
            except OSError:
                stats["errors"].append(agent + ": source discovery unavailable")
                seen.update(r[0] for r in self.db.execute("SELECT sourcePath FROM sessions WHERE agent=?", (agent,)))
                continue
            existing = {row["sourcePath"]: row for row in self.db.execute(
                "SELECT * FROM sessions WHERE agent=?", (agent,))}
            title_sources = (dict(self.db.execute("SELECT sourcePath,titleSource FROM claude_title_sources"))
                             if agent == "claude" else {})
            for path in paths:
                seen.add(str(path))
                stats["files"] += 1
                try:
                    mtime_ns, size = adapter.discovered_metadata(path)
                    old = existing.get(str(path))
                    repair_title = old and (adapter.metadata_needs_refresh(old)
                                           or (agent == "claude" and str(path) not in title_sources))
                    if old and not repair_title and old["mtime"] == mtime_ns and old["size"] == size:
                        if old["warnings"]:
                            stats["errors"].append(agent + ": cached source metadata has parse warnings")
                        continue
                    offset = 0
                    if old and old["mtime"] != -1 and not old["warnings"] and not repair_title and size > old["size"] and fingerprint(path, old["offset"]) == old["fingerprint"]:
                        offset = old["offset"]
                    s = SessionIR(agent=agent, sessionId=path.stem, sourcePath=str(path))
                    if offset:
                        for key in ("sessionId", "title", "cwd", "createdAt", "updatedAt", "latestAgentState"):
                            setattr(s, key, old[key])
                        s._metadata_seen = True
                        if agent == "claude":
                            s._claudeTitleSource = title_sources[str(path)]
                    warning_count = 0
                    incomplete_tail = False

                    def note_warning(warning):
                        nonlocal warning_count, incomplete_tail
                        warning_count += 1
                        if "incomplete trailing" in warning:
                            incomplete_tail = True

                    def consume_record(record):
                        try:
                            adapter.consume(s, record)
                        except (TypeError, ValueError, KeyError, AttributeError):
                            note_warning("unsupported record")
                        # Unknown record kinds are adapter diagnostics, not JSON errors.
                        # Tool-result orphan warnings are not used here: metadata scanning
                        # deliberately discards calls between records.
                        if s.unknownTypes:
                            note_warning("unknown record types: " + ", ".join(s.unknownTypes[:20]))
                            s.unknownTypes.clear()
                        # Metadata indexing intentionally discards tool calls between
                        # records, so an unmatched result is not a useful diagnostic
                        # here. Preserve every other adapter warning before clearing
                        # per-record IR state; otherwise parser conflicts and partial
                        # records silently disappear from the index health signal.
                        for warning in s.parseWarnings:
                            if not warning.startswith("orphan tool result:"):
                                note_warning(warning)
                        s.parseWarnings.clear()
                        # Discard IR content between metadata records.
                        s.messages.clear()
                        s.toolCalls.clear()
                        tool_call_index = getattr(s, "_toolCallById", None)
                        if tool_call_index is not None:
                            tool_call_index.clear()
                        patch_event_index = getattr(s, "_codexPatchEventsByKey", None)
                        if patch_event_index is not None:
                            patch_event_index.clear()
                        s.possibleTodos.clear()
                        s.errors.clear()
                    end, _ = adapter.scanSessionIncrementally(path, offset, consume_record,
                                                              on_warning=note_warning, collect_warnings=False)
                    ref = agent + ":" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
                    if incomplete_tail:
                        s.latestAgentState = "incomplete"
                    if warning_count:
                        stats["errors"].append(agent + ": source metadata has parse warnings")
                    if _alias_identity_changed(old, {
                            "ref": ref, "agent": agent, "sessionId": s.sessionId,
                            "title": s.title or s.sessionId, "cwd": s.cwd,
                            "createdAt": s.createdAt, "sourcePath": str(path)}):
                        alias_changed_refs.setdefault(agent, set()).add(ref)
                        if old is not None and old["ref"] != ref:
                            alias_deleted_refs.setdefault(agent, set()).add(old["ref"])
                    values = (
                        ref, agent, s.sessionId, s.title or s.sessionId, s.cwd, s.createdAt, s.updatedAt,
                        str(path), s.latestAgentState, mtime_ns, size, end,
                        fingerprint(path, end), warning_count)
                    if _search_document_changed(old, values):
                        search_document_changed = True
                        self._mark_search_fts_dirty()
                    updates.append((old, values, getattr(s, "_claudeTitleSource", None)))
                    stats["changed"] += 1
                    stats["bytesRead"] += end - offset
                except OSError as exc:
                    stats["errors"].append(type(exc).__name__ + ": source unavailable")
            adapter.release_discovered_metadata()
        stale = []
        if enabled:
            placeholders = ",".join("?" for _ in enabled)
            for row in self.db.execute(
                    f"SELECT sourcePath,agent,ref FROM sessions WHERE agent IN ({placeholders})", enabled):
                if row[0] not in seen:
                    stale.append((row[0],))
                    alias_deleted_refs.setdefault(row[1], set()).add(row[2])
        if updates or stale or self.db.in_transaction:
            with self.db:
                if not self.db.in_transaction:
                    self.db.execute("BEGIN IMMEDIATE")
                concurrent_write = self.db.execute("PRAGMA data_version").fetchone()[0] != data_version
                skipped_agents = set()
                for old, values, title_source in updates:
                    source_path = values[7]
                    if concurrent_write:
                        current = self.db.execute("SELECT * FROM sessions WHERE sourcePath=?",
                                                  (source_path,)).fetchone()
                        if (tuple(current) if current is not None else None) != (
                                tuple(old) if old is not None else None):
                            stats["changed"] -= 1
                            skipped_agents.add(values[1])
                            continue
                    self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
                    if values[1] == "claude":
                        self.db.execute("INSERT OR REPLACE INTO claude_title_sources VALUES (?,?)",
                                        (source_path, title_source))
                # A concurrent writer may have indexed a source that appeared
                # after discovery. Let the next refresh reconsider stale rows.
                if stale and not concurrent_write:
                    search_document_changed = True
                    self.db.executemany("DELETE FROM sessions WHERE sourcePath=?", stale)
                    self.db.executemany("DELETE FROM claude_title_sources WHERE sourcePath=?", stale)
            if skipped_agents:
                self._snapshot_metadata_cache = {
                    key: value for key, value in self._snapshot_metadata_cache.items()
                    if key[0] not in skipped_agents
                }
        if search_document_changed:
            self._mark_search_fts_dirty()
        for agents, before in alias_cache_baseline.items():
            cached = self._mention_alias_inventory_cache.get(agents)
            if cached is None or cached[0] != before:
                continue
            after = self._mention_alias_inventory_signature(agents)
            if after[1:] != before[1:]:
                self._mention_alias_inventory_cache.pop(agents, None)
                continue
            changed = set().union(*(alias_changed_refs.get(agent, set()) for agent in agents))
            deleted = set().union(*(alias_deleted_refs.get(agent, set()) for agent in agents))
            if not changed and not deleted:
                self._mention_alias_inventory_cache[agents] = (after, cached[1])
                continue
            rows = self._rows_for_refs(changed)
            aliases = self.mention_aliases(rows, return_map=cached[1] is not None) if rows else {}
            if cached[1] is not None:
                inventory = cached[1]
                for ref in deleted:
                    inventory.pop(ref, None)
                inventory.update(aliases)
            after = self._mention_alias_inventory_signature(agents)
            self._mention_alias_inventory_cache[agents] = (after, cached[1])
        return stats
