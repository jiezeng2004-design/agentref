"""Allocation and caching of stable mention aliases."""

ALIAS_INVENTORY_STREAM_THRESHOLD = 20000
ALIAS_INVENTORY_BATCH_SIZE = 4096
_ALIAS_ASCII_TRANSLATION = str.maketrans({
    chr(codepoint): "_" for codepoint in range(128) if not chr(codepoint).isalnum()
})


def _mention_alias_base(value):
    text = str(value)
    if text.isprintable():
        text = " ".join(text.split())
        if len(text) > 200:
            text = text[:199] + "…"
    else:
        from .mentions import short_text
        text = short_text(text, 200)
    alias = (text.translate(_ALIAS_ASCII_TRANSLATION) if text.isascii()
             else "".join(char if char.isalnum() else "_" for char in text))
    return alias.strip("_")[:36] or "未命名会话"


class _IndexAliases:
    def _mention_alias_inventory_signature(self, agents):
        self._load_title_cache()
        data_version = self.db.execute("PRAGMA data_version").fetchone()[0]
        overlays = tuple((name, self.adapters[name].metadata_overlay_signature()) for name in agents)
        return self.db.total_changes, data_version, self._title_cache_signature, overlays

    def ensure_mention_alias_inventory(self, agent=None, force=False):
        """Persist stable aliases for the current ordered metadata inventory."""
        agents = tuple(self.adapters) if agent is None else (agent,) if agent in self.adapters else ()
        if not agents:
            return
        signature = self._mention_alias_inventory_signature(agents)
        cached = self._mention_alias_inventory_cache.get(agents)
        if not force and cached is not None and cached[0] == signature:
            if cached[1] is not None:
                self._mention_alias_inventory_cache[agents] = (signature, None)
            return
        placeholders = ",".join("?" for _ in agents)
        count = self.db.execute(
            f"SELECT count(*) FROM sessions WHERE agent IN ({placeholders})", agents).fetchone()[0]
        if count <= ALIAS_INVENTORY_STREAM_THRESHOLD:
            self.mention_aliases(self.sessions(agent), return_map=False)
        else:
            seeded_empty = False
            with self.db:
                if not self.db.in_transaction:
                    self.db.execute("BEGIN IMMEDIATE")
                existing_alias = self.db.execute(
                    f"SELECT 1 FROM mention_aliases WHERE agent IN ({placeholders}) LIMIT 1",
                    agents).fetchone()
                if existing_alias is None:
                    occupied = set()
                    next_number = {}
                    base_cache = {}
                    missing = object()
                    for rows in self.iter_session_batches(
                            agent, batch_size=ALIAS_INVENTORY_BATCH_SIZE):
                        inserts = []
                        for row in rows:
                            title = row["title"]
                            try:
                                cache_key = (type(title), title)
                                base = base_cache.get(cache_key, missing)
                            except TypeError:
                                cache_key = None
                                base = missing
                            if base is missing:
                                base = _mention_alias_base(title)
                                if cache_key is not None and len(base_cache) < 4096:
                                    base_cache[cache_key] = base
                            key = (row["agent"], base)
                            number = next_number.get(key, 1)
                            alias = base if number == 1 else f"{base}_{number}"
                            while (row["agent"], alias) in occupied:
                                number += 1
                                alias = f"{base}_{number}"
                            occupied.add((row["agent"], alias))
                            if number > 1:
                                next_number[key] = number + 1
                            inserts.append((row["agent"], alias, row["ref"]))
                        if inserts:
                            inserts.sort(key=lambda item: (item[0], item[1]))
                            self.db.executemany(
                                "INSERT OR IGNORE INTO mention_aliases VALUES (?,?,?)", inserts)
                    seeded_empty = True
            if not seeded_empty:
                allocation_state = {}
                for rows in self.iter_session_batches(agent, batch_size=ALIAS_INVENTORY_BATCH_SIZE):
                    self.mention_aliases(rows, return_map=False, allocation_state=allocation_state)
        signature = self._mention_alias_inventory_signature(agents)
        self._mention_alias_inventory_cache[agents] = (signature, None)

    def mention_alias_inventory(self, agent=None, force=False):
        """Reserve stable aliases once per unchanged metadata inventory."""
        agents = tuple(self.adapters) if agent is None else (agent,) if agent in self.adapters else ()
        if not agents:
            return {}
        signature = self._mention_alias_inventory_signature(agents)
        cached = self._mention_alias_inventory_cache.get(agents)
        if not force and cached is not None and cached[0] == signature and cached[1] is not None:
            return cached[1]
        rows = self.sessions(agent)
        aliases = self.mention_aliases(rows)
        signature = self._mention_alias_inventory_signature(agents)
        self._mention_alias_inventory_cache[agents] = (signature, aliases)
        return aliases

    def mention_alias_inventory_is_current(self, agent=None):
        agents = tuple(self.adapters) if agent is None else (agent,) if agent in self.adapters else ()
        if not agents:
            return False
        cached = self._mention_alias_inventory_cache.get(agents)
        return cached is not None and cached[0] == self._mention_alias_inventory_signature(agents)

    def mention_aliases(self, rows, return_map=True, allocation_state=None):
        # Never reuse an emitted name for another session, even after deletion or
        # rename. References already inserted in prompts must retain their target.
        if not rows:
            return {}
        result = {} if return_map else None
        with self.db:
            # Reserve alias space before reading ownership so concurrent callers
            # cannot independently claim the same first alias.
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            alias_base_cache = {}
            missing_base = object()

            def alias_base(title):
                try:
                    key = (type(title), title)
                    base = alias_base_cache.get(key, missing_base)
                except TypeError:
                    return _mention_alias_base(title)
                if base is missing_base:
                    base = _mention_alias_base(title)
                    if len(alias_base_cache) < 4096:
                        alias_base_cache[key] = base
                return base

            agents = tuple(dict.fromkeys(row["agent"] for row in rows))
            agent_placeholders = ",".join("?" for _ in agents)
            existing_alias = self.db.execute(
                f"SELECT 1 FROM mention_aliases WHERE agent IN ({agent_placeholders}) LIMIT 1",
                agents).fetchone()
            if existing_alias is None:
                occupied_by_agent = {}
                next_number = {}
                inserts = []
                for row in rows:
                    base = alias_base(row["title"])
                    key = (row["agent"], base)
                    number = next_number.get(key, 1)
                    alias = base if number == 1 else f"{base}_{number}"
                    aliases_for_agent = occupied_by_agent.setdefault(row["agent"], set())
                    while alias in aliases_for_agent:
                        number += 1
                        alias = f"{base}_{number}"
                    aliases_for_agent.add(alias)
                    next_number[key] = number + 1
                    if result is not None:
                        result[row["ref"]] = alias
                    inserts.append((row["agent"], alias, row["ref"]))
                if inserts:
                    inserts.sort(key=lambda item: (item[0], item[1]))
                    self.db.executemany("INSERT OR IGNORE INTO mention_aliases VALUES (?,?,?)", inserts)
                return result
            bases = {}
            for row in rows:
                bases[row["ref"]] = alias_base(row["title"])
            candidates = {}
            refs_by_base = {}
            for row in rows:
                base = bases[row["ref"]]
                candidates.setdefault(row["agent"], set()).add(base)
                refs_by_base.setdefault((row["agent"], base), []).append(row["ref"])
            owners = {}
            # Read only aliases that this inventory can use as its first choice.
            # Existing base ownership is read in bounded chunks; numbered suffix
            # ownership is prefetched only for bases that can collide.
            for agent, aliases in candidates.items():
                values = sorted(aliases)
                for start in range(0, len(values), 500):
                    page = values[start:start + 500]
                    placeholders = ",".join("?" for _ in page)
                    owners.update({(agent, row["alias"]): row["ref"] for row in self.db.execute(
                        f"SELECT alias,ref FROM mention_aliases WHERE agent=? AND alias IN ({placeholders})",
                        [agent, *page])})
            missing = object()
            numbered_candidates = {}
            candidate_roles = {}
            numbered_loaded_until = {}
            for (agent, base), refs in refs_by_base.items():
                base_owner = owners.get((agent, base))
                if len(refs) > 1 or (base_owner is not None and base_owner not in refs):
                    numbered_loaded_until[(agent, base)] = len(refs) + 1
                    for number in range(2, len(refs) + 2):
                        alias = f"{base}_{number}"
                        numbered_candidates.setdefault(agent, set()).add(alias)
                        candidate_roles.setdefault((agent, alias), []).append((base, number))
            for agent, aliases in numbered_candidates.items():
                values = sorted(aliases)
                for start in range(0, len(values), 500):
                    page = values[start:start + 500]
                    placeholders = ",".join("?" for _ in page)
                    owners.update({(agent, row["alias"]): row["ref"] for row in self.db.execute(
                        f"SELECT alias,ref FROM mention_aliases WHERE agent=? AND alias IN ({placeholders})",
                        [agent, *page])})
            existing_numbers = {}
            # Preserve each ref's already-reserved numbered alias even when
            # inventory order changes; otherwise a reversed duplicate group
            # would scan every earlier suffix for every row.
            for (agent, alias), roles in candidate_roles.items():
                owner = owners.get((agent, alias))
                if owner is not None:
                    for base, number in roles:
                        owner_key = (agent, base, owner)
                        prior = existing_numbers.get(owner_key)
                        if prior is None or number < prior:
                            existing_numbers[owner_key] = number
            next_number = allocation_state if allocation_state is not None else {}
            inserts = []
            for row in rows:
                base = bases[row["ref"]]
                key = (row["agent"], base)
                target = owners.get(key, missing)
                if target is missing:
                    alias = base
                    owners[key] = row["ref"]
                    inserts.append((row["agent"], alias, row["ref"]))
                elif target == row["ref"]:
                    alias = base
                else:
                    assigned_number = existing_numbers.get((row["agent"], base, row["ref"]))
                    if assigned_number is not None:
                        alias = f"{base}_{assigned_number}"
                        number = next_number.get(key, 2)
                        while number <= assigned_number:
                            numbered_alias = owners.get((row["agent"], f"{base}_{number}"), missing)
                            if numbered_alias is missing:
                                break
                            number += 1
                        next_number[key] = number
                        if result is not None:
                            result[row["ref"]] = alias
                        continue
                    number = next_number.get(key, 2)
                    while True:
                        alias = f"{base}_{number}"
                        numbered_key = (row["agent"], alias)
                        target = owners.get(numbered_key, missing)
                        loaded_until = numbered_loaded_until.get(key, 1)
                        if target is missing and number > loaded_until:
                            start = max(loaded_until + 1, number)
                            end = max(number, start + 499)
                            page = [f"{base}_{candidate}" for candidate in range(start, end + 1)]
                            placeholders = ",".join("?" for _ in page)
                            owners.update({(row["agent"], item["alias"]): item["ref"]
                                           for item in self.db.execute(
                                               f"SELECT alias,ref FROM mention_aliases "
                                               f"WHERE agent=? AND alias IN ({placeholders})",
                                               [row["agent"], *page])})
                            numbered_loaded_until[key] = end
                            target = owners.get(numbered_key, missing)
                        if target is missing:
                            owners[numbered_key] = row["ref"]
                            inserts.append((row["agent"], alias, row["ref"]))
                            next_number[key] = number + 1
                            break
                        if target == row["ref"]:
                            next_number[key] = number + 1
                            break
                        number += 1
                if result is not None:
                    result[row["ref"]] = alias
            if inserts:
                inserts.sort(key=lambda item: (item[0], item[1]))
                self.db.executemany("INSERT OR IGNORE INTO mention_aliases VALUES (?,?,?)", inserts)
        return result
