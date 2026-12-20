"""The Python implementation under test. See README.md for the contract."""

import asyncio
import functools
import logging
import os
import sqlite3
import sys
from pathlib import Path

from pydantic import BaseModel

steps = 0
counting = False


def step() -> None:
    global steps
    if counting:
        steps += 1
        if steps == int(os.environ.get("CRASH_AT", 0)):
            os._exit(9)


class _Connection(sqlite3.Connection):
    def commit(self) -> None:
        step()
        super().commit()
        step()


sqlite3.connect = functools.partial(sqlite3.connect, factory=_Connection)  # type: ignore[assignment]

from agentbus import MessageBus, Node, SqliteLog, Topic  # noqa: E402


class Order(BaseModel):
    amount: int


def happen(folder: Path, what: str) -> None:
    step()
    with (folder / "world").open("a") as f:
        f.write(what + "\n")
    step()


class Desk(Node):
    name = "desk"
    subscriptions = ["/orders"]
    publications = ["/approved"]
    durable = True

    async def on_init(self, bus):
        self.bus = bus

    async def on_message(self, msg):
        await self.bus.publish("/approved", msg.payload)


class Till(Node):
    name = "till"
    subscriptions = ["/approved"]
    durable = True

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    async def on_init(self, bus):
        self.bus = bus

    def charge(self, amount: int) -> None:
        happen(self.folder, "charge")

    def receipt(self, idempotency_key: str) -> None:
        happen(self.folder, f"receipt {idempotency_key}")

    async def on_message(self, msg):
        await self.bus.effect(self.charge, {"amount": msg.payload.amount})
        await self.bus.effect(self.receipt, {}, kind="idempotent")


async def main(command: str, folder: Path, *args: str) -> None:
    global counting
    logging.disable(logging.CRITICAL)
    bus = MessageBus(socket_path=None, log_store=SqliteLog(folder / "journal.db"))
    if command == "doubts":
        print(*(e.key for e in bus.in_doubt()), sep="\n")
        return
    if command == "settle":
        key, answer = args
        bus.mark_done(key) if answer == "done" else bus.mark_not_done(key)
        return

    for topic in ("/orders", "/approved"):
        bus.register_topic(Topic[Order](topic))
    ordered = folder / "ordered"
    if not ordered.exists():
        # Both nodes must be known before the order arrives.
        bus.register_node(Desk())
        bus.register_node(Till(folder))
        bus.publish("/orders", Order(amount=10))
        ordered.touch()
        counting = True
    else:
        counting = True
        bus.register_node(Desk())
        bus.register_node(Till(folder))
    await bus.spin(timeout=0.01, drain_timeout=5)
    counting = False
    print("steps", steps)


asyncio.run(main(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:]))
