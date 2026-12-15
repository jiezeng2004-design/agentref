"""Session listing, metadata overlays and reference lookup."""

from ._index_metadata import _session_order_key
from .adapters.base import BaseAdapter


class _IndexQueries:
    def _title_cache_file_signature(self):
        from .titles import CACHE
        try:
            stat = (self.home / CACHE).stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            return ("unavailable", exc.errno)
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _load_title_cache(self):
        from .titles import load_cache
        for _ in range(2):
            before = self._title_cache_file_signature()
            if before == self._title_cache_signature:
                return self._title_cache
            cache = load_cache(self.home)
            after = self._title_cache_file_signature()
            self._title_cache = cache
            if before == after:
                self._title_cache_signature = after
                return cache
            # Do not trust a cache read that overlapped an atomic replacement.
            self._title_cache_signature = object()
        return self._title_cache

    def _rows_for_refs(self, refs):
        result = []
        values = list(dict.fromkeys(refs))
        for start in range(0, len(values), 500):
            page = values[start:start + 500]
            placeholders = ",".join("?" for _ in page)
            result.extend(dict(row) for row in self.db.execute(
                f"SELECT * FROM sessions WHERE ref IN ({placeholders})", page))
        if not result:
            return result
        enabled = tuple(dict.fromkeys(row["agent"] for row in result))
        overlays, _ = self._metadata_overlays(enabled)
        self._overlay_metadata(result, overlays=overlays, title_cache=self._load_title_cache())
        return sorted(result, key=lambda row: (
            _session_order_key(row["updatedAt"], row["createdAt"], row["mtime"]), row["ref"]),
            reverse=True)

    def _metadata_overlays(self, enabled):
        overlays = {}
        sql_supported = True
        for name in enabled:
            adapter = self.adapters[name]
            adapter_type = type(adapter)
            metadata_overlay = getattr(adapter_type, "metadata_overlay", BaseAdapter.metadata_overlay)
            overlay_metadata = getattr(adapter_type, "overlay_metadata", None)
            overlay_title = getattr(adapter_type, "overlay_title", BaseAdapter.overlay_title)
            custom_overlay = overlay_metadata is not BaseAdapter.overlay_metadata
            custom_map = metadata_overlay is not BaseAdapter.metadata_overlay
            custom_title = overlay_title is not BaseAdapter.overlay_title
            if custom_overlay or custom_map or custom_title:
                if not (custom_overlay and custom_map and custom_title):
                    sql_supported = False
                    continue
                overlays[name] = adapter.metadata_overlay()
        return overlays, sql_supported

    def _overlay_metadata(self, result, overlays=None, title_cache=None):
        grouped = {name: [] for name in self.adapters}
        for row in result:
            rows = grouped.get(row["agent"])
            if rows is not None:
                rows.append(row)
        for name, adapter in self.adapters.items():
            rows = grouped[name]
            if rows:
                if overlays is not None and name in overlays:
                    adapter.overlay_metadata(rows, overlays[name])
                else:
                    adapter.overlay_metadata(rows)
        # Browsing only overlays local titles; body extraction is an explicit command.
        from .titles import apply_cached_titles
        apply_cached_titles(self.home, result,
                            cache=title_cache if title_cache is not None else self._load_title_cache())
        return result

    def _all_query_page(self, enabled, limit, offset, include_total=False):
        """Page the unfiltered session list without invoking the keyword matcher."""
        if limit == 0 and not include_total:
            return []
        placeholders = ",".join("?" for _ in enabled)
        total = None
        read_transaction = include_total and not self.db.in_transaction
        try:
            if read_transaction:
                self.db.execute("BEGIN")
            if include_total:
                total = self.db.execute(
                    f"SELECT count(*) FROM sessions WHERE agent IN ({placeholders})", enabled
                ).fetchone()[0]

            if limit == 0:
                rows = []
            else:
                rows = self.sessions(enabled[0] if len(enabled) == 1 else None,
                                     limit=limit, offset=offset)
            return (rows, total) if include_total else rows
        finally:
            if read_transaction and self.db.in_transaction:
                self.db.execute("ROLLBACK")

    def iter_session_batches(self, agent=None, batch_size=512):
        """Yield chronologically ordered, overlaid rows without a full-list copy."""
        if type(batch_size) is not int or not 1 <= batch_size <= 10000:
            raise ValueError("session batch size must be an integer from 1 to 10000")
        enabled = list(self.adapters) if agent is None else [agent] if agent in self.adapters else []
        if not enabled:
            return
        overlays, _ = self._metadata_overlays(enabled)
        title_cache = self._load_title_cache()
        placeholders = ",".join("?" for _ in enabled)
        cursor = self.db.execute(
            f"SELECT * FROM sessions WHERE agent IN ({placeholders}) "
            "ORDER BY agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC",
            enabled)
        try:
            while rows := cursor.fetchmany(batch_size):
                result = [dict(row) for row in rows]
                self._overlay_metadata(result, overlays=overlays, title_cache=title_cache)
                yield result
        finally:
            cursor.close()

    def sessions(self, agent=None, limit=None, offset=0):
        if type(offset) is not int or offset < 0:
            raise ValueError("session offset must be a nonnegative integer")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("session limit must be a nonnegative integer")
        enabled = list(self.adapters) if agent is None else [agent] if agent in self.adapters else []
        if not enabled:
            return []
        placeholders = ",".join("?" for _ in enabled)
        sql = f"SELECT * FROM sessions WHERE agent IN ({placeholders})"
        params = list(enabled)
        if limit is None and offset == 0:
            rows = self.db.execute(sql, params).fetchall()
        else:
            sql += " ORDER BY agentref_session_order(updatedAt,createdAt,mtime) DESC, ref DESC"
            if limit is None:
                sql += " LIMIT -1 OFFSET ?"
                params.append(offset)
            else:
                sql += " LIMIT ? OFFSET ?"
                params.extend((limit, offset))
            rows = self.db.execute(sql, params).fetchall()
        result = [dict(row) for row in rows]
        self._overlay_metadata(result)
        if limit is None and offset == 0:
            return sorted(result, key=lambda row: (
                _session_order_key(row["updatedAt"], row["createdAt"], row["mtime"]), row["ref"]),
                reverse=True)
        return result

    def refs_with_prefix(self, token, agent=None, limit=2):
        """Resolve short public ref tokens without materializing the session list."""
        if (not isinstance(token, str) or not 1 <= len(token) <= 16
                or any(char not in "0123456789abcdef" for char in token)):
            return []
        if type(limit) is not int or not 1 <= limit <= 2:
            raise ValueError("reference prefix limit must be 1 or 2")
        enabled = list(self.adapters) if agent is None else [agent] if agent in self.adapters else []
        if not enabled:
            return []
        placeholders = ",".join("?" for _ in enabled)
        patterns = [f"{name}:{token}*" for name in enabled]
        pattern_where = " OR ".join("ref GLOB ?" for _ in patterns)
        sql = f"SELECT ref,agent FROM sessions WHERE agent IN ({placeholders}) AND ({pattern_where}) ORDER BY ref LIMIT ?"
        rows = self.db.execute(sql, [*enabled, *patterns, limit]).fetchall()
        return [dict(row) for row in rows]
