"""Metadata matching and optional process-local trigram search."""

import sqlite3
from pathlib import Path

from ._index_metadata import _path_name, _search_casefold
from .sources import normalize_selector


_SEARCH_FTS_MIN_ROWS = 20_000
_SEARCH_FTS_QUERY_THRESHOLD = 8
_SEARCH_FTS_MIN_CANDIDATES = 128
_SEARCH_FTS_MAX_CANDIDATES = 1024
_SEARCH_FTS_CANDIDATE_DIVISOR = 64


class _IndexSearch:
    def _invalidate_search_fts(self):
        self.db.execute("DROP TABLE IF EXISTS temp.agentref_search")
        if self.db.in_transaction:
            self.db.commit()
        self._search_fts_ready = False
        self._search_fts_dirty = False
        self._search_fts_data_version = None
        self._search_fts_build_pending = False
        self._search_fts_pending_query = None
        self._search_sparse_queries = 0
        self._search_sparse_query_counts.clear()
        self._search_dense_queries.clear()
        self._search_fts_below_signature = None

    def _mark_search_fts_dirty(self):
        if (self._search_page_queries or self._search_sparse_queries
                or self._search_sparse_query_counts or self._search_fts_build_pending):
            self._search_page_queries = 0
            self._search_sparse_queries = 0
            self._search_sparse_query_counts.clear()
            self._search_fts_build_pending = False
            self._search_fts_pending_query = None
        if self._search_fts_ready:
            self._search_fts_dirty = True

    def _ensure_search_fts(self):
        """Build a process-local trigram candidate index for large histories."""
        if self._search_fts_disabled:
            return False
        try:
            data_version = self.db.execute("PRAGMA data_version").fetchone()[0]
            was_ready = self._search_fts_ready
            if (was_ready and not self._search_fts_dirty
                    and data_version == self._search_fts_data_version):
                self._search_fts_build_pending = False
                self._search_fts_pending_query = None
                return True
            if was_ready:
                self._invalidate_search_fts()
                return False
            current_signature = (data_version, self.db.total_changes)
            if current_signature == self._search_fts_below_signature:
                return False
            rows = self.db.execute("SELECT count(*) FROM sessions").fetchone()[0]
            if rows < _SEARCH_FTS_MIN_ROWS:
                self._search_fts_below_signature = current_signature
                return False
            self.db.execute("""CREATE VIRTUAL TABLE temp.agentref_search USING fts5(
                ref UNINDEXED, title, session_id, cwd,
                tokenize='trigram case_sensitive 1', detail=none)""")

            cursor = self.db.execute("SELECT rowid,ref,title,sessionId,cwd FROM sessions")
            insert_sql = "INSERT INTO temp.agentref_search(rowid,ref,title,session_id,cwd) VALUES (?,?,?,?,?)"
            while batch := cursor.fetchmany(512):
                self.db.executemany(insert_sql, (
                    (row[0], row[1], _search_casefold(row[2]),
                     _search_casefold(row[3]), _search_casefold(row[4]))
                    for row in batch))
            cursor.close()
            after_version = self.db.execute("PRAGMA data_version").fetchone()[0]
            if after_version != data_version:
                self._invalidate_search_fts()
                return False
            self._search_fts_data_version = after_version
            self._search_fts_ready = True
            self._search_fts_dirty = False
            self._search_fts_build_pending = False
            self._search_fts_pending_query = None
            if self.db.in_transaction:
                self.db.commit()
            return True
        except sqlite3.OperationalError:
            if not self._search_fts_ready:
                self._search_fts_disabled = True
            return False

    def _query_page(self, enabled, query, limit, offset, include_total=False):
        if limit == 0 and not include_total:
            return []
        if not query:
            return self._all_query_page(enabled, limit, offset, include_total)
        overlays, sql_supported = self._metadata_overlays(enabled)
        if not sql_supported:
            return None
        from .titles import identity, is_unnamed
        title_cache = self._load_title_cache()
        adapters = self.adapters
        cwd_names = {}
        missing_cwd = object()

        def row_matches(agent, session_id, ref, title, cwd, created_at, source_path, needle):
            title_overlay = overlays.get(agent)
            if agent in overlays and (title_overlay or title == session_id):
                row = {"agent": agent, "sessionId": session_id, "ref": ref, "title": title,
                       "cwd": cwd, "createdAt": created_at, "sourcePath": source_path}
                title = adapters[agent].overlay_title(row, title_overlay)
            cached = title_cache.get(ref)
            if isinstance(cached, dict) and isinstance(cached.get("title"), str) and cached["title"]:
                row = {"agent": agent, "sessionId": session_id, "ref": ref, "title": title,
                       "cwd": cwd, "createdAt": created_at, "sourcePath": source_path}
                if is_unnamed(row) and cached.get("identity") == identity(row):
                    title = cached["title"]
            if needle in title.casefold():
                return 1
            if session_id.casefold().startswith(needle):
                return 1
            cwd_name = cwd_names.get(cwd, missing_cwd)
            if cwd_name is missing_cwd:
                cwd_name = _path_name(cwd).casefold()
                if len(cwd_names) < 1024:
                    cwd_names[cwd] = cwd_name
            return int(needle in cwd_name)

        fts_agents = []
        grams = dict.fromkeys(query[position:position + 3] for position in range(len(query) - 2))
        fts_expression = " AND ".join('"' + gram.replace('"', '""') + '"' for gram in grams)
        page_capacity_fits = (limit is not None
                              and offset + limit <= 9_223_372_036_854_775_807)
        eligible_fts_agents = []
        dense_query_key = (tuple(enabled), query)
        if not title_cache and dense_query_key not in self._search_dense_queries:
            for name in enabled:
                if name not in overlays:
                    eligible_fts_agents.append(name)
                elif (name == "codex" and not overlays[name]
                      and query not in "未命名会话".casefold()):
                    # The only empty-map Codex title rewrite is the unnamed label;
                    # session-ID prefix matching remains covered by the indexed ID field.
                    eligible_fts_agents.append(name)
        sparse_query_key = (tuple(eligible_fts_agents), query)
        if (page_capacity_fits and not self.db.in_transaction and len(query) >= 3
                and "\x00" not in query and eligible_fts_agents):
            self._search_page_queries += 1
            pending_query_matches = (self._search_fts_pending_query is None
                                     or self._search_fts_pending_query == sparse_query_key)
            if self._search_fts_ready or (self._search_fts_build_pending and pending_query_matches):
                if self._ensure_search_fts():
                    history_size = self.db.execute("SELECT count(*) FROM sessions").fetchone()[0]
                    candidate_cap = min(_SEARCH_FTS_MAX_CANDIDATES,
                                        max(_SEARCH_FTS_MIN_CANDIDATES,
                                            history_size // _SEARCH_FTS_CANDIDATE_DIVISOR))
                    candidate_placeholders = ",".join("?" for _ in eligible_fts_agents)
                    candidates = self.db.execute(f"""SELECT s.rowid FROM temp.agentref_search AS f
                        CROSS JOIN sessions AS s ON s.ref=f.ref
                        WHERE s.agent IN ({candidate_placeholders}) AND agentref_search MATCH ?
                        LIMIT ?""", [*eligible_fts_agents, fts_expression, candidate_cap + 1]).fetchmany(candidate_cap + 1)
                    if len(candidates) <= candidate_cap:
                        fts_agents = eligible_fts_agents
                    else:
                        if len(self._search_dense_queries) >= 128:
                            self._search_dense_queries.pop(next(iter(self._search_dense_queries)))
                        self._search_dense_queries[dense_query_key] = True

        self._session_match_state[0] = row_matches
        placeholders = ",".join("?" for _ in enabled)
        order = "agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC"
        total = None
        read_transaction = ((limit is not None and include_total) or bool(fts_agents)) and not self.db.in_transaction
        try:
            if read_transaction:
                data_version = self.db.execute("PRAGMA data_version").fetchone()[0]
                self.db.execute("BEGIN")
                self.db.execute("SELECT rowid FROM sessions LIMIT 1").fetchone()
                version_after_snapshot = self.db.execute("PRAGMA data_version").fetchone()[0]
                if (fts_agents and (version_after_snapshot != data_version
                                    or version_after_snapshot != self._search_fts_data_version)):
                    fts_agents = []
            if limit is not None and offset + limit <= 9_223_372_036_854_775_807:
                if include_total:
                    if fts_agents:
                        fallback_agents = [name for name in enabled if name not in fts_agents]
                        total = 0
                        fts_placeholders = ",".join("?" for _ in fts_agents)
                        count_sql = f"""SELECT count(*) FROM temp.agentref_search AS f
                                      CROSS JOIN sessions AS s ON s.ref=f.ref
                                      WHERE s.agent IN ({fts_placeholders}) AND agentref_search MATCH ?
                                        AND agentref_session_matches(s.agent,s.sessionId,s.ref,s.title,s.cwd,
                                                                     s.createdAt,s.sourcePath,?)"""
                        total += self.db.execute(count_sql, [*fts_agents, fts_expression, query]).fetchone()[0]
                        if fallback_agents:
                            fallback_placeholders = ",".join("?" for _ in fallback_agents)
                            fallback_sql = f"""SELECT count(*) FROM sessions WHERE agent IN ({fallback_placeholders})
                                              AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)"""
                            total += self.db.execute(fallback_sql, [*fallback_agents, query]).fetchone()[0]
                    else:
                        count_sql = f"""SELECT count(*) FROM sessions WHERE agent IN ({placeholders})
                                          AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)"""
                        total = self.db.execute(count_sql, list(enabled) + [query]).fetchone()[0]
                page_capacity = offset + limit
                if not include_total or (limit > 0 and total):
                    if len(enabled) == 1:
                        if enabled[0] in fts_agents:
                            sql = f"""SELECT s.* FROM temp.agentref_search AS f
                                      CROSS JOIN sessions AS s ON s.ref=f.ref
                                      WHERE s.agent=? AND agentref_search MATCH ?
                                        AND agentref_session_matches(s.agent,s.sessionId,s.ref,s.title,s.cwd,
                                                                     s.createdAt,s.sourcePath,?)
                                      ORDER BY {order} LIMIT ? OFFSET ?"""
                            params = [enabled[0], fts_expression, query, limit, offset]
                        else:
                            sql = f"""SELECT * FROM sessions WHERE agent=?
                                      AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)
                                      ORDER BY {order} LIMIT ? OFFSET ?"""
                            params = [enabled[0], query, limit, offset]
                        rows = [dict(row) for row in self.db.execute(sql, params).fetchall()]
                    else:
                        # Each source contributes at most K rows to a global top-K,
                        # so local ordered LIMITs can bound the outer merge sort.
                        arms = []
                        params = []
                        for name in enabled:
                            if name in fts_agents:
                                arms.append(f"""SELECT * FROM (SELECT s.* FROM temp.agentref_search AS f
                                              CROSS JOIN sessions AS s ON s.ref=f.ref
                                              WHERE s.agent=? AND agentref_search MATCH ?
                                                AND agentref_session_matches(s.agent,s.sessionId,s.ref,s.title,s.cwd,
                                                                             s.createdAt,s.sourcePath,?)
                                              ORDER BY {order} LIMIT ?)""")
                                params.extend((name, fts_expression, query, page_capacity))
                            else:
                                arms.append(f"""SELECT * FROM (SELECT * FROM sessions WHERE agent=?
                                              AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)
                                              ORDER BY {order} LIMIT ?)""")
                                params.extend((name, query, page_capacity))
                        sql = f"SELECT * FROM ({' UNION ALL '.join(arms)}) ORDER BY {order} LIMIT ? OFFSET ?"
                        params.extend((limit, offset))
                        rows = [dict(row) for row in self.db.execute(sql, params).fetchall()]
                else:
                    rows = []
            else:
                selected = "*" if not include_total else "*, COUNT(*) OVER() AS _agentrefTotal"
                sql = f"""SELECT {selected} FROM sessions
                          WHERE agent IN ({placeholders})
                            AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)
                          ORDER BY {order}"""
                params = list(enabled) + [query]
                if limit is None:
                    sql += " LIMIT -1 OFFSET ?"
                    params.append(offset)
                else:
                    sql += " LIMIT ? OFFSET ?"
                    params.extend((limit, offset))
                rows = [dict(row) for row in self.db.execute(sql, params).fetchall()]
                total = rows[0]["_agentrefTotal"] if include_total and rows else None
                if include_total:
                    for row in rows:
                        row.pop("_agentrefTotal", None)
            if include_total and total is None:
                count_sql = f"SELECT count(*) FROM sessions WHERE agent IN ({placeholders}) AND agentref_session_matches(agent,sessionId,ref,title,cwd,createdAt,sourcePath,?)"
                total = self.db.execute(count_sql, list(enabled) + [query]).fetchone()[0]
        finally:
            if read_transaction and self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self._session_match_state[0] = None
        result = self._overlay_metadata(rows, overlays=overlays, title_cache=title_cache)
        if (not self._search_fts_ready and not self._search_fts_disabled
                and eligible_fts_agents):
            observed_matches = total if include_total else len(result) if offset == 0 else None
            if observed_matches is not None and observed_matches <= 512:
                previous = self._search_sparse_query_counts.get(sparse_query_key, 0)
                if previous == 0 and len(self._search_sparse_query_counts) >= 128:
                    self._search_sparse_query_counts.pop(next(iter(self._search_sparse_query_counts)))
                self._search_sparse_query_counts[sparse_query_key] = previous + 1
                if previous + 1 >= 2:
                    self._search_fts_build_pending = True
                    self._search_fts_pending_query = sparse_query_key
                if self._search_page_queries >= _SEARCH_FTS_QUERY_THRESHOLD:
                    self._search_sparse_queries += 1
                    if self._search_sparse_queries >= 2:
                        self._search_fts_build_pending = True
                        self._search_fts_pending_query = None
        return (result, total) if include_total else result

    def filter_rows(self, rows, query, agent=None):
        """Apply Index.matches semantics to an already overlaid ordered row set."""
        query, source = normalize_selector(query)
        if source and (source not in self.adapters or (agent and source != agent)):
            return []
        if query in self.adapters:
            return [row for row in rows if row["agent"] == query]
        if ":" in query and query.split(":", 1)[0] in self.adapters:
            agent = query.split(":", 1)[0]
        if agent is not None:
            if agent not in self.adapters:
                return []
            rows = [row for row in rows if row["agent"] == agent]
        exact = [row for row in rows if query in (row["ref"], row["sessionId"],
                                                   row["agent"] + ":" + row["sessionId"])]
        if exact:
            return exact
        alias = (query.partition(":")[2] if source else query).casefold()
        return [row for row in rows if alias in row["title"].casefold()
                or row["sessionId"].casefold().startswith(alias)
                or alias in Path(row["cwd"]).name.casefold()]

    def matches(self, query, agent=None, limit=None, offset=0, include_total=False):
        if type(offset) is not int or offset < 0:
            raise ValueError("session offset must be a nonnegative integer")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("session limit must be a nonnegative integer")
        query, source = normalize_selector(query)
        if source and (source not in self.adapters or (agent and source != agent)):
            return ([], 0) if include_total else []
        if query in self.adapters:
            rows = self.sessions(query, limit=limit, offset=offset)
            if include_total:
                total = self.db.execute("SELECT count(*) FROM sessions WHERE agent=?", (query,)).fetchone()[0]
                return rows, total
            return rows
        if ":" in query and query.split(":", 1)[0] in self.adapters:
            agent = query.split(":", 1)[0]
            row = self.db.execute("SELECT * FROM sessions WHERE agent=? AND ref=?", (agent, query)).fetchone()
            if row is not None:
                if offset or limit == 0:
                    return ([], 1) if include_total else []
                result = self._overlay_metadata([dict(row)])
                return (result, 1) if include_total else result
        enabled = list(self.adapters) if agent is None else [agent] if agent in self.adapters else []
        if not enabled:
            return ([], 0) if include_total else []
        placeholders = ",".join("?" for _ in enabled)
        exact_arms = [
            f"SELECT * FROM sessions WHERE agent IN ({placeholders}) AND ref=?",
            f"SELECT * FROM sessions WHERE agent IN ({placeholders}) AND sessionId=?",
        ]
        exact_params = [*enabled, query, *enabled, query]
        prefix, separator, suffix = query.partition(":")
        if separator and prefix in self.adapters:
            exact_arms.append("SELECT * FROM sessions WHERE agent=? AND sessionId=?")
            exact_params.extend((prefix, suffix))
        exact_refs = [arm.replace("SELECT *", "SELECT ref", 1) for arm in exact_arms]
        exact_union = " UNION ".join(exact_arms)
        exact_ref_union = " UNION ".join(exact_refs)
        # Existence does not need duplicate elimination; keep the indexed arms
        # streaming so a hit can stop at the first matching locator.
        exact_found_sql = f"SELECT 1 FROM ({' UNION ALL '.join(exact_refs)}) LIMIT 1"
        exact_found = self.db.execute(exact_found_sql, exact_params).fetchone() is not None
        if exact_found:
            exact_total = None
            if include_total:
                exact_total = self.db.execute(
                    f"SELECT count(*) FROM ({exact_ref_union})", exact_params).fetchone()[0]
            sql = f"SELECT * FROM ({exact_union}) ORDER BY agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC"
            params = list(exact_params)
            if limit is None and offset:
                sql += " LIMIT -1 OFFSET ?"
                params.append(offset)
            elif limit is not None:
                sql += " LIMIT ? OFFSET ?"
                params.extend((limit, offset))
            rows = [dict(row) for row in self.db.execute(sql, params).fetchall()]
            result = self._overlay_metadata(rows)
            return (result, exact_total) if include_total else result
        alias = (query.partition(":")[2] if source else query).casefold()
        if limit is not None or offset:
            page = self._query_page(enabled, alias, limit, offset, include_total)
            if page is not None:
                return page
        rows = self.sessions(agent)
        matches = [r for r in rows if alias in r["title"].casefold()
                   or r["sessionId"].casefold().startswith(alias)
                   or alias in Path(r["cwd"]).name.casefold()]
        page = matches[offset:offset + limit] if limit is not None else matches[offset:]
        return (page, len(matches)) if include_total else page
