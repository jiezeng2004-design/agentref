"""Public entry point for the shared session index."""

import hashlib
import os
import sqlite3
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from ._index_aliases import (
    ALIAS_INVENTORY_BATCH_SIZE, ALIAS_INVENTORY_STREAM_THRESHOLD, _IndexAliases, _mention_alias_base,
)
from ._index_metadata import (
    SEARCH_DOCUMENT_POSITIONS, SESSION_COLUMNS, _ISO_ORDER_CACHE, _ISO_ORDER_CACHE_SEEN,
    _iso_session_order_key, _path_name, _search_casefold,
)
from ._index_queries import _IndexQueries
from ._index_refresh import _IndexRefresh, fingerprint
from ._index_schema import _BUSY_TIMEOUT_MS, _IndexSchema, _configure_index_connection
from ._index_search import _IndexSearch
from .adapters.base import BaseAdapter
from .adapters.registry import default_adapters
from .core import SessionIR


class Index(_IndexSchema, _IndexRefresh, _IndexQueries, _IndexSearch, _IndexAliases):
    def __init__(self, data_dir=None, adapters=None):
        self.adapters = {a.agent: a for a in (adapters if adapters is not None else default_adapters())}
        self._snapshot_metadata_cache = {}
        self._title_cache_signature = object()
        self._title_cache = {}
        self._mention_alias_inventory_cache = {}
        self._search_page_queries = 0
        self._search_sparse_queries = 0
        self._search_sparse_query_counts = {}
        self._search_fts_build_pending = False
        self._search_fts_pending_query = None
        self._search_dense_queries = {}
        self._search_fts_ready = False
        self._search_fts_dirty = False
        self._search_fts_disabled = False
        self._search_fts_data_version = None
        self._search_fts_below_signature = None
        self.home = Path(data_dir or os.environ.get("AGENTREF_HOME", Path.home() / ".agentref")).expanduser().resolve()
        for adapter in self.adapters.values():
            if adapter.index_mode not in ("incremental", "snapshot"):
                raise ValueError("unsupported adapter index mode")
            if any(self.home.is_relative_to(r) for r in adapter.roots):
                raise ValueError("AgentRef index must not be inside foreign session roots")
        self.home.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.home / "index.sqlite3", timeout=_BUSY_TIMEOUT_MS / 1000)
        try:
            _configure_index_connection(self.db)
            self._initialize_connection()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def read(self, row):
        if row["agent"] not in self.adapters:
            raise ValueError("source agent is not enabled")
        adapter = self.adapters[row["agent"]]
        return adapter.read_indexed(row)
