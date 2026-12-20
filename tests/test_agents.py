"""Agents by ID: turn-taking, memory, and what a crash may not change."""

import asyncio
from collections import defaultdict

import pytest
from pydantic import BaseModel

from agentbus import MessageBus, Node, SqliteLog, Topic
from agentbus.agents import AgentQueues
from agentbus.errors import AgentBusError
from agentbus.message import Message


class Note(BaseModel):
    who: str
    n: int = 0


class Memory(BaseModel):
    seen: list[int] = []


class Keeper(Node):
    """Remembers every number it was sent, separately for each ``who``."""

    name = "keeper"
    subscriptions = ["/notes"]
    publications = ["/kept"]
    concurrency = 50
    durable = True
    agent_state = Memory

    def agent_id(self, msg):
        return msg.payload.who

    async def on_init(self, bus):
        self.bus = bus

    async def on_message(self, msg):
        self.bus.state().seen.append(msg.payload.n)
        await self.work(msg)

    async def work(self, msg):
        pass


@pytest.fixture
def open_bus(tmp_path):
    logs = []

    def _open(*nodes: Node) -> MessageBus:
        logs.append(SqliteLog(tmp_path / "journal.db"))
        bus = MessageBus(socket_path=None, log_store=logs[-1])
        for name in ("/notes", "/kept"):
            bus.register_topic(Topic[Note](name))
        for node in nodes:
            bus.register_node(node)
        return bus

    yield _open
    for log in logs:
        log.close()


def memory(bus: MessageBus, who: str, node: str = "keeper") -> list[int]:
    saved = bus._core._store.agents.load(node, who)
    return Memory.model_validate_json(saved).seen if saved else []


# ── Turn-taking ───────────────────────────────────────────────────────────────


async def test_one_message_per_agent_at_a_time_in_order_others_in_parallel(open_bus):
    running: set[str] = set()
    peak = 0

    class Busy(Keeper):
        async def work(self, msg):
            nonlocal peak
            assert msg.payload.who not in running
            running.add(msg.payload.who)
            peak = max(peak, len(running))
            await asyncio.sleep(0.002)
            running.discard(msg.payload.who)

    bus = open_bus(Busy())
    for n in range(20):
        for who in "abcdefgh":
            bus.publish("/notes", Note(who=who, n=n))
    result = await bus.spin(max_messages=160, timeout=10)
    assert result.messages_processed == 160
    assert result.per_node["keeper"].errors == 0
    assert peak == 8
    assert all(memory(bus, who) == list(range(20)) for who in "abcdefgh")


async def test_agents_work_without_a_durable_log_if_they_need_no_memory():
    seen = defaultdict(list)

    class Plain(Node):
        name = "plain"
        subscriptions = ["/notes"]
        concurrency = 10

        def agent_id(self, msg):
            return msg.payload.who

        async def on_message(self, msg):
            await asyncio.sleep(0.001 * (msg.payload.n % 3))
            seen[msg.payload.who].append(msg.payload.n)

    bus = MessageBus(socket_path=None)
    bus.register_topic(Topic[Note]("/notes"))
    bus.register_node(Plain())
    for n in range(40):
        bus.publish("/notes", Note(who="ab"[n % 2], n=n))
    await bus.spin(max_messages=40, timeout=5)
    assert seen == {"a": list(range(0, 40, 2)), "b": list(range(1, 40, 2))}


def test_a_long_line_for_one_agent_is_bounded_in_memory():
    queues = AgentQueues(queue_size=10)

    def msg(n):
        return Message(source_node="t", topic="/notes", payload=Note(who="a", n=n), offset=n)

    assert queues.enter("a", msg(1))
    assert not any(queues.enter("a", msg(n)) for n in range(2, 101))
    assert queues.waiting == 99
    assert queues._busy["a"].queue.in_memory == 10
    for n in range(2, 101):
        following = queues.leave("a")
        assert following.offset == n
        assert queues.enter("a", following)
    assert queues.leave("a") is None
    assert queues._busy == {}  # an idle agent takes no memory


async def test_errors_of_one_agent_do_not_stop_the_others(open_bus):
    class Fussy(Keeper):
        async def work(self, msg):
            if msg.payload.who == "bad":
                raise RuntimeError

    bus = open_bus(Fussy())
    for n in range(30):
        bus.publish("/notes", Note(who="bad", n=n))
    bus.publish("/notes", Note(who="good", n=1))
    await bus.spin(max_messages=31, timeout=5)
    assert memory(bus, "good") == [1]
    assert memory(bus, "bad") == []  # a failed message changes nothing


async def test_failing_agent_id_is_reported_and_skipped(open_bus):
    class Broken(Keeper):
        def agent_id(self, msg):
            return {"a": "a"}[msg.payload.who]

    bus = open_bus(Broken())
    bus.publish("/notes", Note(who="b", n=1))
    bus.publish("/notes", Note(who="a", n=2))
    await bus.spin(max_messages=2, timeout=5)
    assert memory(bus, "a") == [2]


def test_memory_needs_a_durable_log():
    bus = MessageBus(socket_path=None)
    with pytest.raises(AgentBusError, match="SqliteLog"):
        bus.register_node(type("K", (Keeper,), {"durable": False})())


# ── Crashes ───────────────────────────────────────────────────────────────────


async def test_unfinished_messages_resume_in_order_and_count_once(open_bus):
    class Stuck(Keeper):
        async def work(self, msg):
            if (msg.payload.who, msg.payload.n) == ("a", 2):
                await asyncio.sleep(60)  # still running when the process stops

    bus = open_bus(Stuck())
    for n in range(5):
        for who in "ab":
            bus.publish("/notes", Note(who=who, n=n))
    await bus.spin(timeout=0.2)
    assert (memory(bus, "a"), memory(bus, "b")) == ([0, 1], [0, 1, 2, 3, 4])

    bus = open_bus(Keeper())
    await bus.spin(timeout=0.2)
    assert memory(bus, "a") == memory(bus, "b") == [0, 1, 2, 3, 4]


async def test_message_published_twice_changes_the_memory_once(open_bus):
    class Sender(Node):
        name = "sender"
        subscriptions = ["/kept"]
        publications = ["/notes"]
        max_retries = 1
        tries = 0

        async def on_init(self, bus):
            self.bus = bus

        async def on_message(self, msg):
            await self.bus.publish("/notes", msg.payload)
            self.tries += 1
            if self.tries == 1:
                raise RuntimeError("after publishing")

    bus = open_bus(Keeper(), sender := Sender())
    bus.publish("/kept", Note(who="a", n=7))
    await bus.spin(timeout=0.3)
    assert sender.tries == 2
    assert memory(bus, "a") == [7]


async def test_answered_request_is_not_asked_again_after_a_restart(open_bus):
    """The answering agent already finished, so it would not answer a second time."""

    class Asker(Node):
        name = "asker"
        subscriptions = ["/questions"]
        publications = ["/notes"]
        durable = True
        answers: list[int] = []

        def __init__(self, die: bool) -> None:
            self.die = die

        async def on_init(self, bus):
            self.bus = bus

        async def on_message(self, msg):
            reply = await self.bus.request("/notes", msg.payload, reply_on="/kept", timeout=1)
            if self.die:
                await asyncio.sleep(60)
            self.answers.append(reply.payload.n)

    class Answerer(Keeper):
        async def work(self, msg):
            total = sum(self.bus.state().seen)
            await self.bus.publish(
                "/kept", Note(who="a", n=total), correlation_id=msg.correlation_id
            )

    def start(die: bool) -> MessageBus:
        bus = open_bus(Answerer())
        bus.register_topic(Topic[Note]("/questions"))
        bus.register_node(Asker(die))
        return bus

    bus = start(die=True)
    bus.publish("/questions", Note(who="a", n=5))
    await bus.spin(timeout=0.2)
    assert Asker.answers == []

    bus = start(die=False)
    await bus.spin(timeout=0.3)
    assert Asker.answers == [5]
    assert memory(bus, "a") == [5]


# ── Actions in doubt ──────────────────────────────────────────────────────────


async def test_doubt_stops_one_agent_and_keeps_its_messages_in_order(open_bus):
    charged = []

    def charge(who: str, n: int) -> None:
        charged.append((who, n))
        if (who, n) in (("a", 1), ("a", 3)) and charged.count((who, n)) == 1:
            raise TimeoutError

    class Till(Keeper):
        async def work(self, msg):
            await self.bus.effect(charge, {"who": msg.payload.who, "n": msg.payload.n})

    bus = open_bus(Till())
    for n in range(5):
        for who in "ab":
            bus.publish("/notes", Note(who=who, n=n))
    await bus.spin(timeout=0.3)
    assert memory(bus, "b") == [0, 1, 2, 3, 4]
    assert memory(bus, "a") == [0]
    assert len(bus.in_doubt()) == 1

    bus = open_bus(Till())  # the order must survive a restart too
    bus.publish("/notes", Note(who="a", n=5))
    await bus.spin(timeout=0.2)
    assert memory(bus, "a") == [0]

    bus.mark_done(bus.in_doubt()[0].key)
    await bus.spin(timeout=0.2)
    assert memory(bus, "a") == [0, 1, 2]  # and 3 is now in doubt

    bus.mark_not_done(bus.in_doubt()[0].key)
    await bus.spin(timeout=0.2)
    assert memory(bus, "a") == [0, 1, 2, 3, 4, 5]
    assert bus.in_doubt() == []
    assert [n for who, n in charged if who == "a"] == [0, 1, 2, 3, 3, 4, 5]
