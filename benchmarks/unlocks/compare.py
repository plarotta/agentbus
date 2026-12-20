"""The cases without today's bus, to separate design from language.

- bare: call the agent's function in a loop. No bus, no ids, nothing saved. Python
  can't go faster than this.
- lean: a minimal core (routing, order, saving) written in Python, see lean.py.
- rust: the same core in Rust. Agents are still Python functions.
- inside: the agent's rule runs in Rust too, so no message reaches Python.

Build the Rust sketch first; see README.md.
"""

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict

import lean
import unlocks
from cases import CARD, Frame, Memory, Raw

CORES = {"lean": lean, "rust": unlocks}


def show(case: str, needed: float, **rates: float) -> None:
    cells = "   ".join(f"{name} {rate:>11,.0f}" for name, rate in rates.items())
    print(f"{case:9} needs {needed:>10,.0f}   {cells}", flush=True)


async def bare(handler, payloads) -> float:
    start = time.perf_counter()
    for payload in payloads:
        await handler(payload)
    return len(payloads) / (time.perf_counter() - start)


async def through_core(module, handler, make, count: int) -> float:
    """Publish and handle ``count`` messages, each in a task of its own as on the bus."""
    core = module.Core()
    loop = asyncio.get_running_loop()

    async def handle(msg):
        await handler(msg.payload)
        core.finish(msg)

    start = time.perf_counter()
    done = 0
    while done < count:
        for i in range(done, min(done + 1000, count)):
            core.publish(make(i))
        while batch := core.next(500):
            for msg in batch:
                asyncio.Task(handle(msg), loop=loop, eager_start=True)
            done += len(batch)
        await asyncio.sleep(0)
    return count / (time.perf_counter() - start)


async def streams() -> None:
    tails: defaultdict[str, str] = defaultdict(str)
    cut: set[str] = set()

    async def guard(payload):
        delta = json.loads(payload.data)["choices"][0]["delta"]["content"]
        tail = tails[payload.who] = (tails[payload.who] + delta)[-40:]
        if CARD.search(tail):
            cut.add(payload.who)

    line = json.dumps({"id": "x", "choices": [{"index": 0, "delta": {"content": " token"}}]})
    make = lambda i: Raw(who=str(i % 10_000), data=line)  # noqa: E731
    show(
        "streams",
        5_000_000,
        bare=await bare(guard, [make(i) for i in range(200_000)]),
        **{name: await through_core(core, guard, make, 200_000) for name, core in CORES.items()},
        inside=unlocks.native_streams(line, 100_000, 10_000_000),
    )


async def world() -> None:
    nearest: dict[str, int] = {}

    async def look(payload):
        nearest[payload.who] = payload.n

    make = lambda i: Raw(who=str(i % 20_000), n=i)  # noqa: E731
    show(
        "world",
        9_000_000,
        bare=await bare(look, [make(i) for i in range(300_000)]),
        **{name: await through_core(core, look, make, 300_000) for name, core in CORES.items()},
        inside=unlocks.native_world(100_000, 179, 30),
    )


async def market() -> None:
    orders = 0

    async def trade(payload):
        nonlocal orders
        orders += payload.n < 5000

    price = Raw(who="ACME", n=5000)
    show(
        "market",
        10_000_000,
        bare=await bare(trade, [price] * 1_000_000),
        **{
            name: await through_core(core, trade, lambda i: price, 500_000)
            for name, core in CORES.items()
        },
        inside=unlocks.native_market(10_000, 2_000),
    )


async def voice() -> None:
    talking: set[str] = set()
    sound = bytes(range(160))

    async def listen(payload):
        if sum(payload.audio) > 160 * 100:
            talking.add(payload.call)

    make = lambda i: Frame(call=str(i % 2000), audio=sound)  # noqa: E731
    show(
        "voice",
        2_000_000,
        bare=await bare(listen, [make(i) for i in range(200_000)]),
        **{name: await through_core(core, listen, make, 200_000) for name, core in CORES.items()},
        inside=unlocks.native_voice(sound, 20_000, 10_000_000),
    )


async def payments() -> None:
    rates = {name: await pay_through(core) for name, core in CORES.items()}
    show("payments", 30_000, **rates)


async def pay_through(module, count: int = 50_000) -> float:
    """Saves the same things as the Python bus. An action waits until its start is on disk."""
    loop = asyncio.get_running_loop()
    desk, till = module.Core(), module.Core()

    def saved(waiters) -> None:
        for waiter in waiters:
            waiter.set_result(None)

    with tempfile.TemporaryDirectory() as folder:
        path = f"{folder}/journal.db"
        journal = module.Journal(path, loop, saved)
        memory: dict[str, str] = {}
        remaining = count
        everything = loop.create_future()

        async def charge(n: int) -> str:
            return "ok"

        async def approve(msg):
            payload = msg.payload
            offset = till.publish(payload, payload.who)
            journal.publish(
                count + offset, "/approved", payload.__pydantic_serializer__.to_json(payload)
            )
            journal.finish(msg, "desk", b"")
            desk.finish(msg)

        async def pay(msg):
            nonlocal remaining
            payload = msg.payload
            state = Memory.model_validate_json(memory.get(payload.who, "{}"))
            state.seen += 1
            waiter = loop.create_future()
            key = journal.begin(msg, "charge", json.dumps({"n": payload.n}), waiter)
            await waiter
            journal.done(key, json.dumps(await charge(payload.n)).encode())
            memory[payload.who] = saved_state = state.model_dump_json()
            journal.finish(msg, "till", saved_state.encode())
            till.finish(msg)
            remaining -= 1
            if not remaining:
                everything.set_result(None)

        start = time.perf_counter()
        tasks = set()
        for i in range(count):
            order = Raw(who=f"customer-{i % 10_000}", n=i)
            journal.publish(
                desk.publish(order), "/orders", order.__pydantic_serializer__.to_json(order)
            )
        while not everything.done():
            for core, handler in ((desk, approve), (till, pay)):
                for msg in core.next(1000):
                    task = asyncio.Task(handler(msg), loop=loop, eager_start=True)
                    if not task.done():
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
            await asyncio.sleep(0)
        journal.close()
        rate = count / (time.perf_counter() - start)

        db = sqlite3.connect(path)
        assert db.execute("SELECT count(*) FROM effects WHERE state='done'").fetchone() == (count,)
        assert db.execute("SELECT count(*) FROM finished").fetchone() == (2 * count,)
        assert db.execute(
            "SELECT sum(json_extract(state,'$.seen')) FROM agent_state"
        ).fetchone() == (count,)
        db.close()
    return rate


if __name__ == "__main__":
    for case in (streams, payments, world, market, voice):
        if len(sys.argv) == 1 or case.__name__ in sys.argv[1:]:
            asyncio.run(case())
