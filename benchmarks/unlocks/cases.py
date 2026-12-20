"""Workloads meant to be out of reach for the Python bus. See README.md.

    uv run python benchmarks/unlocks/cases.py [case ...]

Each case runs on the public API, at full speed on one core, and prints how many
units it got through a second, next to the number the use case needs.
"""

import asyncio
import json
import logging
import random
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel

from agentbus import MessageBus, Node, SqliteLog, Topic

CARD = re.compile(r"\b\d{4} \d{4} \d{4} \d{4}\b")


class Raw(BaseModel):
    who: str
    data: str = ""
    n: int = 0


class Frame(BaseModel):
    call: str
    audio: bytes


class Memory(BaseModel):
    seen: int = 0


def bus(*topics: Topic, log=None) -> MessageBus:
    b = MessageBus(socket_path=None, log_store=log)
    for topic in topics:
        b.register_topic(topic)
    return b


def report(case: str, rate: float, needed: float, unit: str) -> None:
    verdict = "PASS" if rate >= needed else f"FAIL, {needed / rate:.0f}x short"
    print(f"{case:10} {rate:>12,.0f} {unit}/s   needs {needed:>9,.0f}   {verdict}", flush=True)


async def streams() -> None:
    """100,000 replies at 50 chunks a second, each cut off if a card number appears."""

    class Guard(Node):
        name = "guard"
        subscriptions = ["/chunks"]
        queue_size = 0
        tails: defaultdict[str, str] = defaultdict(str)
        cut: set[str] = set()

        async def on_message(self, msg):
            delta = json.loads(msg.payload.data)["choices"][0]["delta"]["content"]
            tail = (self.tails[msg.payload.who] + delta)[-40:]
            self.tails[msg.payload.who] = tail
            if CARD.search(tail):
                self.cut.add(msg.payload.who)

    b = bus(Topic[Raw]("/chunks"))
    b.register_node(Guard())
    line = json.dumps({"id": "x", "choices": [{"index": 0, "delta": {"content": " token"}}]})
    count = 50_000
    start = time.perf_counter()
    for i in range(count):
        b.publish("/chunks", Raw(who=str(i % 10_000), data=line))
    await b.spin(max_messages=count)
    report("streams", count / (time.perf_counter() - start), 5_000_000, "chunks")


async def payments() -> None:
    """30,000 payments a second: approve, charge, remember, every step crash-safe."""
    folder = Path(tempfile.mkdtemp())

    async def charge(n: int) -> str:
        return "ok"

    class Desk(Node):
        name = "desk"
        subscriptions = ["/orders"]
        publications = ["/approved"]
        durable = True
        concurrency = 100

        async def on_init(self, b):
            self.bus = b

        async def on_message(self, msg):
            await self.bus.publish("/approved", msg.payload)

    class Till(Node):
        name = "till"
        subscriptions = ["/approved"]
        durable = True
        concurrency = 1000
        agent_state = Memory

        def agent_id(self, msg):
            return msg.payload.who

        async def on_init(self, b):
            self.bus = b

        async def on_message(self, msg):
            self.bus.state().seen += 1
            await self.bus.effect(charge, {"n": msg.payload.n})

    log = SqliteLog(folder / "journal.db")
    b = bus(Topic[Raw]("/orders"), Topic[Raw]("/approved"), log=log)
    b.register_node(Desk())
    b.register_node(Till())
    count = 5_000
    start = time.perf_counter()
    for i in range(count):
        b.publish("/orders", Raw(who=f"customer-{i % 1000}", n=i))
    await b.spin(max_messages=2 * count)
    report("payments", count / (time.perf_counter() - start), 30_000, "payments")
    log.close()
    shutil.rmtree(folder)


async def world() -> None:
    """100,000 creatures, each telling its neighbours where it is 30 times a second."""
    agents, side = 20_000, 80  # same crowding as 100,000 on a map of 179 x 179
    rng = random.Random(0)

    class Creatures(Node):
        name = "creatures"
        subscriptions = ["/seen"]
        queue_size = 0
        nearest: dict[str, int] = {}

        async def on_message(self, msg):
            self.nearest[msg.payload.who] = msg.payload.n

    b = bus(Topic[Raw]("/seen"))
    b.register_node(Creatures())
    cells = defaultdict(list)
    for i in range(agents):
        cells[rng.randrange(side), rng.randrange(side)].append(i)
    sent = 0
    start = time.perf_counter()
    for group in cells.values():
        for a in group:
            for other in group:
                if a != other:
                    b.publish("/seen", Raw(who=str(other), n=a))
                    sent += 1
    await b.spin(max_messages=sent)
    report("world", sent / (time.perf_counter() - start), 9_000_000, "sightings")


async def market() -> None:
    """10,000 trading agents that all see every price, 1,000 prices a second."""
    traders = 10_000
    orders = 0

    class Trader(Node):
        subscriptions = ["/price"]
        queue_size = 0

        def __init__(self, i: int) -> None:
            self.name = f"trader-{i}"
            self.limit = i

        async def on_message(self, msg):
            nonlocal orders
            if msg.payload.n < self.limit:
                orders += 1

    b = bus(Topic[Raw]("/price"))
    for i in range(traders):
        b.register_node(Trader(i))
    ticks = 10
    await b._init_phase()
    start = time.perf_counter()
    for i in range(ticks):
        b.publish("/price", Raw(who="ACME", n=5000 + i))
    await b.spin(max_messages=ticks * traders)
    report("market", ticks * traders / (time.perf_counter() - start), 10_000_000, "views")


async def voice() -> None:
    """20,000 phone calls, 50 sound frames a second each way, ready to be interrupted."""

    class Ear(Node):
        name = "ear"
        subscriptions = ["/audio"]
        queue_size = 0
        talking: set[str] = set()

        async def on_message(self, msg):
            if sum(msg.payload.audio) > 160 * 100:
                self.talking.add(msg.payload.call)

    b = bus(Topic[Frame]("/audio"))
    b.register_node(Ear())
    frame = bytes(range(160))
    count = 50_000
    start = time.perf_counter()
    for i in range(count):
        b.publish("/audio", Frame(call=str(i % 2000), audio=frame))
    await b.spin(max_messages=count)
    report("voice", count / (time.perf_counter() - start), 2_000_000, "frames")


async def rehearsal() -> None:
    """Replay a million recorded decisions against a changed rule in a minute."""
    folder = Path(tempfile.mkdtemp())
    log = SqliteLog(folder / "journal.db")
    b = bus(Topic[Raw]("/requests"), log=log)
    count = 50_000
    for i in range(count):
        b.publish("/requests", Raw(who=str(i), data="x" * 200, n=i % 300))
    start = time.perf_counter()
    changed = sum((m.payload.n > 100) != (m.payload.n > 80) for m in log.read(topic="/requests"))
    assert changed
    report("rehearsal", count / (time.perf_counter() - start), 1_000_000 / 60, "decisions")
    log.close()
    shutil.rmtree(folder)


async def recovery() -> None:
    """Pick up 100,000 unfinished conversations after a crash, in 10 seconds."""
    folder = Path(tempfile.mkdtemp())

    class Support(Node):
        name = "support"
        subscriptions = ["/tickets"]
        durable = True
        concurrency = 1000
        agent_state = Memory

        def agent_id(self, msg):
            return msg.payload.who

        async def on_init(self, b):
            self.bus = b

        async def on_message(self, msg):
            self.bus.state().seen += 1

    count = 100_000
    log = SqliteLog(folder / "journal.db")
    b = bus(Topic[Raw]("/tickets"), log=log)
    b.register_node(Support())
    for i in range(count):
        b.publish("/tickets", Raw(who=str(i)))
    log.close()
    start = time.perf_counter()
    log = SqliteLog(folder / "journal.db")
    b = bus(Topic[Raw]("/tickets"), log=log)
    b.register_node(Support())
    await b.spin(max_messages=count)
    report("recovery", count / (time.perf_counter() - start), 10_000, "agents")
    log.close()
    shutil.rmtree(folder)


async def firehose() -> None:
    """2,000 public posts a second, 100,000 agents each waiting for one word."""
    words = [f"word{i}" for i in range(100_000)]
    rng = random.Random(0)
    woken = 0

    class Desk(Node):
        name = "desk"
        subscriptions = ["/posts"]
        queue_size = 0
        watchers = {word: i for i, word in enumerate(words)}

        async def on_message(self, msg):
            nonlocal woken
            woken += sum(word in self.watchers for word in msg.payload.data.split())

    b = bus(Topic[Raw]("/posts"))
    b.register_node(Desk())
    posts = [" ".join(rng.choices(words, k=30)) for _ in range(1000)]
    count = 20_000
    start = time.perf_counter()
    for i in range(count):
        b.publish("/posts", Raw(who="x", data=posts[i % 1000]))
    await b.spin(max_messages=count)
    report("firehose", count / (time.perf_counter() - start), 2_000, "posts")


CASES = [streams, payments, world, market, voice, rehearsal, recovery, firehose]

if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    for case in CASES:
        if len(sys.argv) == 1 or case.__name__ in sys.argv[1:]:
            asyncio.run(case())
