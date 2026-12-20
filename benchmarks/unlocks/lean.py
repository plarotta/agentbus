"""The Rust sketch's design, written in Python. Shows how much is design, how much is Rust."""

import sqlite3
from collections import deque
from uuid import uuid4, uuid5


class Msg:
    __slots__ = ("agent", "id", "offset", "payload")

    def __init__(self, offset, payload, agent) -> None:
        self.offset = offset
        self.id = uuid4()
        self.payload = payload
        self.agent = agent


class Core:
    def __init__(self) -> None:
        self.offset = 0
        self.ready: deque[Msg] = deque()
        self.busy: dict[str, deque[Msg]] = {}

    def publish(self, payload, agent=None) -> int:
        self.offset += 1
        self.ready.append(Msg(self.offset, payload, agent))
        return self.offset

    def next(self, limit: int) -> list[Msg]:
        batch: list[Msg] = []
        while self.ready and len(batch) < limit:
            msg = self.ready.popleft()
            if msg.agent is not None:
                if msg.agent in self.busy:
                    self.busy[msg.agent].append(msg)
                    continue
                self.busy[msg.agent] = deque()
            batch.append(msg)
        return batch

    def finish(self, msg: Msg) -> None:
        if msg.agent is not None:
            self.ready.extendleft(reversed(self.busy.pop(msg.agent)))


class Journal:
    """Saves in batches on the event loop. A thread is far slower: SQLite releases the
    interpreter lock for every statement and waits to get it back."""

    def __init__(self, path, event_loop, saved) -> None:
        self._loop = event_loop
        self._saved = saved
        self._writes: list = []
        self._waiters: list = []
        self._commits = 0
        self._db = db = sqlite3.connect(path)
        db.executescript(
            """PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE journal(offset INTEGER PRIMARY KEY, id TEXT, topic TEXT, payload BLOB);
            CREATE TABLE effects(key TEXT PRIMARY KEY, args TEXT, state TEXT, result BLOB);
            CREATE TABLE agent_state(node TEXT, agent TEXT, state BLOB, PRIMARY KEY(node, agent))
                WITHOUT ROWID;
            CREATE TABLE finished(node TEXT, message_id TEXT, offset INTEGER,
                PRIMARY KEY(node, message_id)) WITHOUT ROWID;
            CREATE TABLE cursors(node TEXT PRIMARY KEY, offset INTEGER);"""
        )

    def _add(self, *writes) -> None:
        if not self._writes:
            self._loop.call_soon(self._flush)
        self._writes.extend(writes)

    def _flush(self) -> None:
        if not self._writes:
            return
        for sql, params in self._writes:
            self._db.execute(sql, params)
        self._db.commit()
        self._commits += 1
        self._writes.clear()
        waiters, self._waiters = self._waiters, []
        self._saved(waiters)

    def publish(self, offset, topic, payload) -> None:
        row = (offset, str(uuid4()), topic, payload)
        self._add(("INSERT INTO journal VALUES (?,?,?,?)", row))

    def begin(self, msg, tool, args, waiter) -> str:
        key = str(uuid5(msg.id, f"{tool}\0{args}"))
        self._waiters.append(waiter)
        self._add(("INSERT INTO effects VALUES (?,?,'started',NULL)", (key, args)))
        return key

    def done(self, key, result) -> None:
        sql = "UPDATE effects SET state='done', result=? WHERE key=?"
        self._add((sql, (result, key)))

    def finish(self, msg, node, state) -> None:
        writes = [
            ("INSERT INTO finished VALUES (?,?,?)", (node, str(msg.id), msg.offset)),
            ("INSERT OR REPLACE INTO cursors VALUES (?,?)", (node, msg.offset)),
        ]
        if msg.agent is not None:
            row = (node, msg.agent, state)
            writes.append(("INSERT OR REPLACE INTO agent_state VALUES (?,?,?)", row))
        self._add(*writes)

    def close(self) -> int:
        self._flush()
        self._db.close()
        return self._commits
