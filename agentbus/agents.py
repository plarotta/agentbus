"""Agents by ID: one node serving any number of agents.

A node that defines ``agent_id(msg)`` is many agents in one. Messages for the same
agent are handled one at a time and in order, and different agents run in
parallel. Each agent can have a state of its own, which is loaded for a message
and saved when the message is finished. Between messages an agent is a row in the
journal and takes no memory.

``AgentQueues`` decides whose turn it is. ``AgentStore`` saves an agent's state
and the fact that a message was finished in one transaction, so a message changes
the state exactly once, even if it is delivered again after a crash.
"""

import sqlite3

from agentbus.message import Message
from agentbus.node_queue import NodeQueue

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_state (
    node           TEXT NOT NULL,
    agent          TEXT NOT NULL,
    state          TEXT NOT NULL,
    PRIMARY KEY (node, agent)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS finished (
    node           TEXT NOT NULL,
    message_id     TEXT NOT NULL,
    offset         INTEGER NOT NULL,
    PRIMARY KEY (node, message_id)
) WITHOUT ROWID;
"""


class _Line:
    """Messages waiting for an agent that is busy."""

    def __init__(self, queue_size: int) -> None:
        self.queue = NodeQueue(maxsize=queue_size)
        self.next_offset: int | None = None


class AgentQueues:
    """Lets one message per agent through at a time, in order."""

    def __init__(self, queue_size: int) -> None:
        self._queue_size = queue_size
        # Busy agents only. None until a second message has to wait.
        self._busy: dict[str, _Line | None] = {}
        self.waiting = 0

    def enter(self, agent: str, msg: Message) -> bool:
        """True if it is this message's turn. Otherwise it waits in line."""
        if agent not in self._busy:
            self._busy[agent] = None
            return True
        line = self._busy[agent]
        if line is None:
            line = self._busy[agent] = _Line(self._queue_size)
        if line.next_offset is not None and line.next_offset == msg.offset:
            line.next_offset = None
            return True
        line.queue.put_nowait(msg)
        self.waiting += 1
        return False

    def leave(self, agent: str) -> Message | None:
        """The agent's message is finished. Returns the next one in line, if any."""
        line = self._busy[agent]
        if line is None or line.queue.empty():
            del self._busy[agent]
            return None
        msg = line.queue.get_nowait()
        self.waiting -= 1
        line.next_offset = msg.offset
        return msg


class AgentStore:
    """Agent state inside a ``SqliteLog``'s database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(_SCHEMA)

    def load(self, node: str, agent: str) -> str | None:
        row = self._conn.execute(
            "SELECT state FROM agent_state WHERE node = ? AND agent = ?", (node, agent)
        ).fetchone()
        return row[0] if row else None

    def is_finished(self, node: str, message_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM finished WHERE node = ? AND message_id = ?", (node, message_id)
        ).fetchone()
        return row is not None

    def finish(
        self, node: str, agent: str, msg: Message, *, state: str | None, cursor: int | None
    ) -> None:
        """Save everything that finishing a message changes, or nothing."""
        if state is not None:
            self._conn.execute(
                "INSERT OR REPLACE INTO agent_state VALUES (?, ?, ?)", (node, agent, state)
            )
        self._conn.execute(
            "INSERT OR IGNORE INTO finished VALUES (?, ?, ?)", (node, msg.id, msg.offset)
        )
        self._conn.execute("DELETE FROM held WHERE node = ? AND offset = ?", (node, msg.offset))
        if cursor is not None:
            self._conn.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (node, cursor))
        self._conn.commit()
