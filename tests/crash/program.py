"""The Python implementation under test. See README.md for the contract."""

import asyncio
import functools
import json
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
    customer: str
    n: int


class Memory(BaseModel):
    orders: list[int] = []


ORDERS = [Order(customer="ann", n=1), Order(customer="ben", n=1), Order(customer="ann", n=2)]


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
    concurrency = 10
    agent_state = Memory

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def agent_id(self, msg):
        return msg.payload.customer

    async def on_init(self, bus):
        self.bus = bus

    def charge(self, customer: str, n: int) -> None:
        happen(self.folder, f"charge {customer} {n}")

    def receipt(self, customer: str, n: int, idempotency_key: str) -> None:
        happen(self.folder, f"receipt {customer} {n} {idempotency_key}")

    async def on_message(self, msg):
        order = msg.payload.model_dump()
        self.bus.state().orders.append(msg.payload.n)
        await self.bus.effect(self.charge, order)
        await self.bus.effect(self.receipt, order, kind="idempotent")


async def main(command: str, folder: Path, *args: str) -> None:
    global counting
    logging.disable(logging.CRITICAL)
    log = SqliteLog(folder / "journal.db")
    bus = MessageBus(socket_path=None, log_store=log)
    if command == "doubts":
        for e in bus.in_doubt():
            order = json.loads(e.args)
            print(e.key, order["customer"], order["n"])
        return
    if command == "settle":
        key, answer = args
        bus.mark_done(key) if answer == "done" else bus.mark_not_done(key)
        return
    if command == "memory":
        print(*Memory.model_validate_json(log.agents.load("till", args[0]) or "{}").orders)
        return

    for topic in ("/orders", "/approved"):
        bus.register_topic(Topic[Order](topic))
    ordered = folder / "ordered"
    counting = ordered.exists()
    bus.register_node(Desk())
    bus.register_node(Till(folder))
    if not ordered.exists():
        for order in ORDERS:
            bus.publish("/orders", order)
        ordered.touch()
        counting = True
    await bus.spin(timeout=0.01, drain_timeout=5)
    counting = False
    print("steps", steps)


asyncio.run(main(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:]))
