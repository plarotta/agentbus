"""Durable message journal — a SQLite-backed ``LogStore``.

Swap it into a ``BusCore`` (or ``MessageBus(log_store=...)``) to make the log
survive process restarts, enabling resume-after-kill replay. Structurally
satisfies ``core.LogStore``; needs no extra dependency (stdlib ``sqlite3``).

Offsets are the table's ``AUTOINCREMENT`` primary key: monotonic and never
reused, even across restarts and after ``prune`` — exactly the cursor semantics
replay needs. Mirrors ``memory.py``'s model: one thread-affine connection,
called synchronously from the synchronous ``BusCore.publish`` (so no executor /
thread-pool, which would violate SQLite's thread affinity).

``read`` hydrates each row to a typed ``Message`` against the *current* schema
registry and **skips** (with a warning) any entry whose payload no longer
validates — schema drift never aborts a replay.
"""

import json
import logging
import sqlite3
from collections import deque
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel

from agentbus.agents import AgentStore
from agentbus.contracts import TOPIC_SCHEMAS, Envelope
from agentbus.effects import EffectLedger
from agentbus.errors import TopicSchemaError
from agentbus.message import Message
from agentbus.topic import _match_pattern

logger = logging.getLogger(__name__)

_TAIL_MAXLEN_DEFAULT = 10_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    offset         INTEGER PRIMARY KEY AUTOINCREMENT,
    id             TEXT NOT NULL,
    ts             TEXT NOT NULL,
    topic          TEXT NOT NULL,
    source_node    TEXT NOT NULL,
    correlation_id TEXT,
    reply_to       TEXT,
    payload        TEXT NOT NULL,
    trace_id       TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_topic ON journal(topic);
CREATE INDEX IF NOT EXISTS idx_journal_reply ON journal(correlation_id)
    WHERE correlation_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS cursors (
    node           TEXT PRIMARY KEY,
    offset         INTEGER NOT NULL
);
"""


def _payload_json(payload: object) -> str:
    if isinstance(payload, BaseModel):
        return payload.model_dump_json()  # handles nested datetimes/UUIDs
    return json.dumps(payload)


class SqliteLog:
    """Durable ``LogStore`` backed by a SQLite file.

    ``tail`` is a bounded in-memory cache of recently appended messages for fast
    introspection; it starts empty on reopen (durable history still comes back
    through ``read``, which queries SQLite).
    """

    def __init__(
        self,
        path: str | Path,
        *,
        schemas: dict | None = None,
        tail_maxlen: int = _TAIL_MAXLEN_DEFAULT,
    ) -> None:
        self.path = str(path)
        self.schemas = TOPIC_SCHEMAS if schemas is None else schemas
        self.tail: deque[Message] = deque(maxlen=tail_maxlen)
        self._conn = sqlite3.connect(self.path)
        # Don't wait for the disk on every publish. A crash of this process loses
        # nothing; a power cut can lose the last few messages.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        if "trace_id" not in {row[1] for row in self._conn.execute("PRAGMA table_info(journal)")}:
            self._conn.execute("ALTER TABLE journal ADD COLUMN trace_id TEXT")
        self._conn.commit()
        self.effects = EffectLedger(self._conn)
        self.agents = AgentStore(self._conn)

    def append(self, msg: Message) -> Message:
        cur = self._conn.execute(
            "INSERT INTO journal"
            "(id, ts, topic, source_node, correlation_id, reply_to, payload, trace_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                msg.id,
                msg.timestamp.isoformat(),
                msg.topic,
                msg.source_node,
                msg.correlation_id,
                msg.reply_to,
                _payload_json(msg.payload),
                msg.trace_id,
            ),
        )
        self._conn.commit()
        offset = cur.lastrowid
        stamped = msg.model_copy(update={"offset": offset})
        self.tail.append(stamped)
        return stamped

    def read(
        self, *, from_offset: int = 0, topic: str | None = None, limit: int | None = None
    ) -> Iterator[Message]:
        cur = self._conn.execute(
            "SELECT offset, id, ts, topic, source_node, correlation_id, reply_to, payload, "
            "trace_id FROM journal WHERE offset > ? ORDER BY offset",
            (from_offset,),
        )
        count = 0
        for offset, id_, ts, t, source_node, cid, reply_to, payload_json, trace_id in cur:
            if topic is not None and not _match_pattern(topic, t):
                continue
            env = Envelope(
                id=id_,
                timestamp=ts,
                source_node=source_node,
                topic=t,
                correlation_id=cid,
                trace_id=trace_id,
                reply_to=reply_to,
                offset=offset,
                payload=json.loads(payload_json),
            )
            try:
                msg = env.to_message(registry=self.schemas)
            except TopicSchemaError as e:
                logger.warning("replay: skipping offset %d on %r (schema drift): %s", offset, t, e)
                continue
            yield msg
            count += 1
            if limit is not None and count >= limit:
                return

    def latest_offset(self) -> int:
        # sqlite_sequence holds the AUTOINCREMENT high-water mark, which survives
        # pruning of old rows — so the cutover offset stays monotonic.
        row = self._conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'journal'"
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def prune(self, before_offset: int) -> int:
        # Keep what a held message needs to run again, and actions with a key of
        # their own, which later messages may refer to.
        cur = self._conn.execute(
            "DELETE FROM journal WHERE offset < ? AND offset NOT IN (SELECT offset FROM held)",
            (before_offset,),
        )
        self._conn.execute(
            "DELETE FROM effects WHERE offset < ? AND state = 'done' AND NOT custom_key "
            "AND offset NOT IN (SELECT offset FROM held)",
            (before_offset,),
        )
        self._conn.execute("DELETE FROM finished WHERE offset < ?", (before_offset,))
        self._conn.commit()
        while self.tail and self.tail[0].offset is not None and self.tail[0].offset < before_offset:
            self.tail.popleft()
        return cur.rowcount

    def load_cursor(self, node: str) -> int | None:
        row = self._conn.execute("SELECT offset FROM cursors WHERE node = ?", (node,)).fetchone()
        return int(row[0]) if row is not None else None

    def save_cursor(self, node: str, offset: int) -> None:
        self._conn.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (node, offset))
        self._conn.commit()

    def find_reply(self, topic: str, correlation_id: str) -> Message | None:
        row = self._conn.execute(
            "SELECT offset FROM journal WHERE correlation_id = ? AND topic = ? LIMIT 1",
            (correlation_id, topic),
        ).fetchone()
        return next(self.read(from_offset=row[0] - 1, limit=1), None) if row else None

    def close(self) -> None:
        self._conn.close()
