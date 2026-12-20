"""The queue of messages waiting for a node: a window in memory, the rest on disk."""

import asyncio
import logging
import pickle
import sqlite3
import zlib
from collections import deque
from typing import NamedTuple

from agentbus.message import Message

logger = logging.getLogger(__name__)


class _OnDisk(NamedTuple):
    """Stands in, at its place in the queue, for a message kept on disk."""

    topic: str
    row: int


class NodeQueue(asyncio.Queue[Message]):
    """FIFO queue that never fills up and never loses a message.

    ``maxsize`` caps the messages held in memory (0 = keep them all there).
    Further messages are compressed into a private temporary database, which
    SQLite deletes when it is closed, and come back in order as the node catches
    up. One that can't be pickled or written waits in memory instead.

    This is overflow space, not a durable log: it goes away with the process.
    """

    _queue: deque[Message | _OnDisk]

    def _init(self, maxsize: int) -> None:
        self._queue = deque()
        self.in_memory = 0
        self._disk: sqlite3.Connection | None = None
        self._store_failed = False
        self._to_front = False

    def full(self) -> bool:
        return False

    def put_front(self, msg: Message) -> None:
        """Add a message ahead of all others."""
        self._to_front = True
        try:
            self.put_nowait(msg)
        finally:
            self._to_front = False

    def drop_oldest(self, topic: str) -> Message | None:
        """Remove and return the oldest waiting message from ``topic``, if any."""
        for i, entry in enumerate(self._queue):
            if entry.topic == topic:
                del self._queue[i]
                return self._take(entry)
        return None

    def _put(self, item: Message) -> None:
        if self._to_front:  # about to be taken, so not worth storing
            self._queue.appendleft(item)
            self.in_memory += 1
            return
        if 0 < self.maxsize <= self.in_memory:
            try:
                self._queue.append(self._store(item))
                return
            except Exception as e:
                if not self._store_failed:
                    self._store_failed = True
                    logger.warning(
                        "Could not store a waiting message from %r on disk, "
                        "keeping it in memory. Further failures are not logged: %s",
                        item.topic,
                        e,
                    )
        self._queue.append(item)
        self.in_memory += 1

    def _get(self) -> Message:
        return self._take(self._queue.popleft())

    def _store(self, msg: Message) -> _OnDisk:
        body = zlib.compress(pickle.dumps(msg), level=1)
        if self._disk is None:
            # An empty name means a private temporary database. Only one thread
            # uses it at a time, but nodes may be registered from another one.
            self._disk = sqlite3.connect("", isolation_level=None, check_same_thread=False)
            self._disk.execute("CREATE TABLE waiting (id INTEGER PRIMARY KEY, body BLOB)")
        row = self._disk.execute("INSERT INTO waiting (body) VALUES (?)", (body,)).lastrowid
        assert row is not None
        return _OnDisk(msg.topic, row)

    def _take(self, entry: Message | _OnDisk) -> Message:
        """Return the message for an entry already removed from the queue."""
        if isinstance(entry, Message):
            self.in_memory -= 1
            return entry
        assert self._disk is not None
        (body,) = self._disk.execute(
            "SELECT body FROM waiting WHERE id = ?", (entry.row,)
        ).fetchone()
        self._disk.execute("DELETE FROM waiting WHERE id = ?", (entry.row,))
        if len(self._queue) == self.in_memory:  # caught up: give the disk space back
            self._disk.close()
            self._disk = None
        msg: Message = pickle.loads(zlib.decompress(body))
        return msg

    def __del__(self) -> None:
        if self._disk is not None:
            self._disk.close()
