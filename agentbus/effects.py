"""The effect ledger: run actions on the outside world without silently repeating them.

A row is written to disk before an action starts and completed when it returns.
When the same message is handled again, after a retry or a crash:

- a finished action returns its recorded result and does not run again;
- an unfinished ``read`` or ``idempotent`` action runs again, the latter with the
  same idempotency key, so the receiver can recognise it;
- an unfinished ``write`` is in doubt: it may or may not have happened. It never
  runs again by itself. ``InDoubt`` is raised and the message is held until
  someone settles the question.

The rules live here, apart from the bus, so another implementation can follow
them. ``tests/crash`` checks them from outside the process.
"""

import asyncio
import inspect
import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, get_type_hints
from uuid import NAMESPACE_OID, uuid5

from pydantic import BaseModel, TypeAdapter
from pydantic_core import to_json, to_jsonable_python

from agentbus.errors import AgentBusError, EffectNotDone, InDoubt

EffectKind = Literal["read", "idempotent", "write"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS effects (
    key            TEXT PRIMARY KEY,
    custom_key     INTEGER NOT NULL,
    node           TEXT NOT NULL,
    message_id     TEXT NOT NULL,
    offset         INTEGER NOT NULL,
    tool           TEXT NOT NULL,
    kind           TEXT NOT NULL,
    args           TEXT NOT NULL,
    state          TEXT NOT NULL,
    result         TEXT,
    error          TEXT,
    wanted_args    TEXT
);
CREATE INDEX IF NOT EXISTS idx_effects_message ON effects(message_id, node, tool);
CREATE TABLE IF NOT EXISTS held (
    node           TEXT NOT NULL,
    offset         INTEGER NOT NULL,
    key            TEXT NOT NULL,
    agent          TEXT,
    PRIMARY KEY (node, offset)
);
CREATE INDEX IF NOT EXISTS idx_held_agent ON held(node, agent);
"""


@dataclass
class Attempt:
    """One try at handling one message.

    Everything the handler does is numbered from the start of the attempt, so a
    second attempt gives the same actions and messages the same ids.
    """

    node: str
    message_id: str
    offset: int
    state: BaseModel | None = None
    claimed: set[str] = field(default_factory=set)
    _counts: Counter[str] = field(default_factory=Counter)

    def next_id(self, what: str) -> str:
        n = self._counts[what]
        self._counts[what] += 1
        return str(uuid5(NAMESPACE_OID, "\0".join((self.node, self.message_id, what, str(n)))))


@dataclass(frozen=True)
class Effect:
    """A recorded action.

    ``state`` is ``started`` (outcome unknown), ``conflict`` (finished, but when
    the message was handled again the node asked for ``wanted_args`` instead) or
    ``done``.
    """

    key: str
    node: str
    message_id: str
    tool: str
    kind: EffectKind
    args: str
    state: Literal["started", "conflict", "done"]
    result: str | None
    error: str | None
    wanted_args: str | None


_COLUMNS = "key, node, message_id, tool, kind, args, state, result, error, wanted_args"


class EffectLedger:
    """Ledger tables inside a ``SqliteLog``'s database. One process at a time."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(_SCHEMA)
        self._running: dict[str, asyncio.Event] = {}

    # ── Running actions ────────────────────────────────────────────────────

    async def run(
        self,
        attempt: Attempt,
        fn: Callable[..., Any],
        args: dict[str, Any],
        kind: EffectKind,
        key: str | None,
    ) -> Any:
        tool = getattr(fn, "__qualname__", type(fn).__name__)
        # Check these first: once the action has run it is too late to refuse.
        hints = get_type_hints(fn) if hasattr(fn, "__annotations__") else {}
        returns: TypeAdapter[Any] = TypeAdapter(hints.get("return", Any))
        args_json = json.dumps(to_jsonable_python(args), sort_keys=True)

        custom_key = key is not None
        effect = self._find(attempt, tool, args_json, kind, key)
        if effect is not None:
            key = effect.key
        while key is None or (effect is None and not custom_key and self._get(key)):
            key = attempt.next_id(f"{tool}\0{args_json}")
        attempt.claimed.add(key)

        while key in self._running:  # another handler is doing this right now
            await self._running[key].wait()
            effect = self._get(key)

        if effect is not None:
            if effect.state == "done" and (effect.args == args_json or kind == "read"):
                return returns.validate_json(effect.result or "null")
            if effect.state == "done":
                self._conn.execute(
                    "UPDATE effects SET state = 'conflict', wanted_args = ? WHERE key = ?",
                    (args_json, key),
                )
                self._conn.commit()
                effect = self._get(key)
                assert effect is not None
            if effect.state == "conflict" or effect.kind == "write" or effect.args != args_json:
                raise InDoubt(key, _describe(effect))

        if effect is None and kind != "read":
            self._insert(attempt, key, custom_key, tool, kind, args_json, "started", None)
        self._running[key] = asyncio.Event()
        try:
            out = fn(**args, **({"idempotency_key": key} if kind == "idempotent" else {}))
            if inspect.isawaitable(out):
                out = await out
            # Whatever comes back is recorded: the action has happened.
            result = to_json(out, serialize_unknown=True).decode()
            if kind == "read":
                self._insert(attempt, key, custom_key, tool, kind, args_json, "done", result)
            else:
                self._conn.execute(
                    "UPDATE effects SET state = 'done', result = ?, error = NULL WHERE key = ?",
                    (result, key),
                )
                self._conn.commit()
        except EffectNotDone:
            self._conn.execute("DELETE FROM effects WHERE key = ?", (key,))
            self._conn.commit()
            raise
        except Exception as e:
            self._conn.execute("UPDATE effects SET error = ? WHERE key = ?", (repr(e), key))
            self._conn.commit()
            raise
        finally:
            self._running.pop(key).set()
        # The same value a later attempt would get, not the original object.
        return returns.validate_json(result)

    def _find(
        self, attempt: Attempt, tool: str, args: str, kind: EffectKind, key: str | None
    ) -> Effect | None:
        """The recorded action this call refers to, None if it is a new one."""
        if key is not None:
            return self._get(key)
        open_rows = [
            e
            for e in self._select(
                "node = ? AND message_id = ? AND tool = ? AND NOT custom_key ORDER BY rowid",
                (attempt.node, attempt.message_id, tool),
            )
            # Not yet asked for in this attempt, or tried and left unfinished.
            if e.key not in attempt.claimed or (e.state != "done" and e.key not in self._running)
        ]
        for e in open_rows:
            if e.args == args:
                return e
        # A different action of the same kind is outstanding, so this can't be
        # treated as new: it may be the same decision, made differently.
        return next(iter(open_rows), None) if kind != "read" else None

    # ── Settling doubts ────────────────────────────────────────────────────

    def in_doubt(self) -> list[Effect]:
        """Actions whose outcome someone has to settle, oldest first."""
        return [
            e
            for e in self._select("state != 'done' ORDER BY rowid", ())
            if e.key not in self._running
        ]

    def mark_done(self, key: str, result: Any = None) -> None:
        self._require_in_doubt(key)
        self._conn.execute(
            "UPDATE effects SET state = 'done', result = ?, error = NULL, "
            "args = COALESCE(wanted_args, args), wanted_args = NULL WHERE key = ?",
            (to_json(result).decode(), key),
        )
        self._conn.commit()

    def mark_not_done(self, key: str) -> None:
        self._require_in_doubt(key)
        self._conn.execute("DELETE FROM effects WHERE key = ?", (key,))
        self._conn.commit()

    def _require_in_doubt(self, key: str) -> None:
        if key not in {e.key for e in self.in_doubt()}:
            raise AgentBusError(f"No action in doubt has the key {key!r}")

    def unfinished(self, attempt: Attempt) -> list[Effect]:
        """Actions this message started whose outcome is unknown."""
        return [
            e
            for e in self._select(
                "node = ? AND message_id = ? AND state != 'done' ORDER BY rowid",
                (attempt.node, attempt.message_id),
            )
            if e.key not in self._running
        ]

    # ── Held messages ──────────────────────────────────────────────────────

    def hold(self, node: str, offset: int, key: str, agent: str | None) -> None:
        """Remember to handle this message again once ``key`` is settled."""
        self._conn.execute(
            "INSERT OR REPLACE INTO held VALUES (?, ?, ?, ?)", (node, offset, key, agent)
        )
        self._conn.commit()

    def blocking(self, node: str, agent: str) -> str | None:
        """Key of the unsettled action that an agent's next message must wait for."""
        row = self._conn.execute(
            "SELECT key FROM held WHERE node = ? AND agent = ? AND key IN "
            "(SELECT key FROM effects WHERE state != 'done') LIMIT 1",
            (node, agent),
        ).fetchone()
        return row[0] if row else None

    def release(self, node: str, offset: int) -> None:
        self._conn.execute("DELETE FROM held WHERE node = ? AND offset = ?", (node, offset))
        self._conn.commit()

    def settled_messages(self, node: str) -> list[int]:
        """Offsets of held messages that can be handled again."""
        rows = self._conn.execute(
            "SELECT offset FROM held WHERE node = ? AND key NOT IN "
            "(SELECT key FROM effects WHERE state != 'done') ORDER BY offset",
            (node,),
        )
        return [offset for (offset,) in rows]

    # ── Storage ────────────────────────────────────────────────────────────

    def _get(self, key: str) -> Effect | None:
        return next(iter(self._select("key = ?", (key,))), None)

    def _select(self, where: str, params: tuple[Any, ...]) -> list[Effect]:
        rows = self._conn.execute(f"SELECT {_COLUMNS} FROM effects WHERE {where}", params)
        return [Effect(*row) for row in rows]

    def _insert(
        self,
        attempt: Attempt,
        key: str,
        custom_key: bool,
        tool: str,
        kind: EffectKind,
        args: str,
        state: str,
        result: str | None,
    ) -> None:
        # Starting an action must survive a power cut, so wait for the disk. This
        # also saves everything before it, including the message being handled.
        if state == "started":
            self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute(
            "INSERT INTO effects (key, custom_key, node, message_id, offset, tool, kind, args, "
            "state, result) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                custom_key,
                attempt.node,
                attempt.message_id,
                attempt.offset,
                tool,
                kind,
                args,
                state,
                result,
            ),
        )
        self._conn.commit()
        self._conn.execute("PRAGMA synchronous=NORMAL")


def _describe(effect: Effect) -> str:
    call = f"{effect.node}: {effect.tool}({effect.args})"
    if effect.state == "conflict":
        return f"{call} already ran, but the node now asks for {effect.wanted_args}"
    reason = effect.error or "the process stopped before it returned"
    return f"{call} was started, but its outcome is unknown ({reason})"
