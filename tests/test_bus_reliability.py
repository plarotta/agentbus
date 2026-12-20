"""Delivery guarantees: parallelism, retry, queue limits and crash recovery."""

import asyncio

import pytest
from pydantic import BaseModel

from agentbus import MessageBus, Node, SqliteLog, Topic
from agentbus.errors import AgentBusError


class _P(BaseModel):
    n: int = 0


def _bus(log_store=None) -> MessageBus:
    bus = MessageBus(socket_path=None, log_store=log_store)
    for name in ("/in", "/other"):
        bus.register_topic(Topic[_P](name))
    return bus


# ── concurrency ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("mode", "expected"), [("parallel", 4), ("serial", 1)])
async def test_concurrency_limits_messages_in_flight(mode, expected):
    live = peak = 0

    class Worker(Node):
        name = "worker"
        subscriptions = ["/in"]
        concurrency = 4
        concurrency_mode = mode

        async def on_message(self, msg):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1

    bus = _bus()
    bus.register_node(Worker())
    for n in range(12):
        bus.publish("/in", _P(n=n))
    result = await bus.spin(max_messages=12, timeout=5)
    assert result.messages_processed == 12
    assert peak == expected


# ── retry ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("retries", "attempts", "errors"), [(0, 1, 1), (1, 2, 1), (3, 3, 0)])
async def test_failed_handler_is_retried_up_to_max_retries(retries, attempts, errors):
    seen = []

    class Flaky(Node):
        name = "flaky"
        subscriptions = ["/in"]
        max_retries = retries

        async def on_message(self, msg):
            seen.append(msg.payload.n)
            if len(seen) < 3:
                raise RuntimeError("transient")

    bus = _bus()
    bus.register_node(Flaky())
    bus.publish("/in", _P(n=7))
    await bus.spin(max_messages=1, timeout=5)
    assert seen == [7] * attempts
    events = [m.payload.event for m in bus.history("/system/lifecycle")]
    assert events.count("error") == errors


# ── queue limits ──────────────────────────────────────────────────────────────


class Collector(Node):
    name = "collector"
    subscriptions = ["/in", "/other"]

    def __init__(self) -> None:
        self.seen: list[tuple[str, int]] = []

    async def on_message(self, msg):
        self.seen.append((msg.topic, msg.payload.n))


async def test_burst_is_delivered_in_order_with_a_bounded_number_in_memory(caplog):
    bus = _bus()
    bus.register_node(node := Collector())
    for n in range(1500):
        bus.publish("/in", _P(n=n))
    queue = bus._nodes["collector"].queue
    assert (queue.qsize(), queue.in_memory) == (1500, 100)
    # One warning when it starts falling behind, one more at ten times that.
    assert caplog.text.count("falling behind") == 2

    await bus.spin(max_messages=1500, timeout=5)
    assert node.seen == [("/in", n) for n in range(1500)]
    assert queue._disk is None  # disk space released once caught up


async def test_order_holds_while_publishing_and_consuming_overlap():
    bus = _bus()
    bus.register_node(node := Collector())
    for n in range(900):
        bus.publish("/in", _P(n=n))
        if n % 3 == 0:
            await bus.spin_once()
    await bus.spin(max_messages=600, timeout=5)
    assert node.seen == [("/in", n) for n in range(900)]


async def test_queue_size_zero_keeps_everything_in_memory():
    node = type("Unlimited", (Collector,), {"queue_size": 0})()
    bus = _bus()
    bus.register_node(node)
    for n in range(500):
        bus.publish("/in", _P(n=n))
    assert bus._nodes["collector"].queue.in_memory == 500


async def test_message_that_cannot_be_stored_waits_in_memory(caplog):
    class Local(BaseModel):  # defined in a function, so it can't be pickled
        n: int = 0

    bus = MessageBus(socket_path=None)
    bus.register_topic(Topic[Local]("/in"))
    bus.register_topic(Topic[_P]("/other"))
    bus.register_node(node := Collector())
    expected = []
    for n in range(300):
        topic, model = ("/in", Local) if n % 2 else ("/other", _P)
        bus.publish(topic, model(n=n))
        expected.append((topic, n))
    assert caplog.text.count("keeping it in memory") == 1
    await bus.spin(max_messages=300, timeout=5)
    assert node.seen == expected


async def test_drop_oldest_topic_never_evicts_another_topics_messages():
    bus = MessageBus(socket_path=None)
    bus.register_topic(Topic[_P]("/in"))
    bus.register_topic(Topic[_P]("/other", backpressure_policy="drop-oldest"))
    bus.register_node(node := Collector())
    for n in range(200):
        bus.publish("/in", _P(n=n))
        bus.publish("/other", _P(n=n))
    await bus.spin(timeout=0.3)
    assert [n for topic, n in node.seen if topic == "/in"] == list(range(200))
    latest = [n for topic, n in node.seen if topic == "/other"]
    assert len(latest) == 50  # as many as were waiting when the queue filled up
    assert latest == list(range(150, 200))


# ── crash recovery ────────────────────────────────────────────────────────────


class Durable(Node):
    name = "durable"
    subscriptions = ["/in"]
    durable = True

    def __init__(self, stop_at: int | None = None) -> None:
        self.seen: list[int] = []
        self.stop_at = stop_at

    async def on_message(self, msg):
        if msg.payload.n == self.stop_at:
            await asyncio.sleep(60)  # still running when the process dies
        self.seen.append(msg.payload.n)


@pytest.fixture
def open_log(tmp_path):
    logs = []

    def _open() -> SqliteLog:
        logs.append(SqliteLog(tmp_path / "journal.db"))
        return logs[-1]

    yield _open
    for log in logs:
        log.close()


async def test_durable_node_resumes_unfinished_messages_after_restart(open_log):
    bus = _bus(open_log())
    bus.register_node(first := Durable(stop_at=3))
    for n in range(6):
        bus.publish("/in", _P(n=n))
        bus.publish("/other", _P(n=100 + n))
    await bus.spin(timeout=0.2)
    assert first.seen == [0, 1, 2]

    bus = _bus(open_log())
    bus.register_node(second := Durable())
    bus.publish("/in", _P(n=6))
    await bus.spin(timeout=0.2)
    assert second.seen == [3, 4, 5, 6]  # in order, each once, ahead of new work

    bus = _bus(open_log())
    bus.register_node(third := Durable())
    await bus.spin(timeout=0.1)
    assert third.seen == []


async def test_durable_backlog_is_bounded_in_memory_after_restart(open_log):
    bus = _bus(open_log())
    bus.register_node(Durable())
    for n in range(500):
        bus.publish("/in", _P(n=n))
    assert bus._nodes["durable"].queue.in_memory == 100  # and the process dies here

    bus = _bus(open_log())
    bus.register_node(node := Durable())
    assert bus._nodes["durable"].queue.in_memory == 100
    await bus.spin(max_messages=500, timeout=5)
    assert node.seen == list(range(500))


async def test_new_durable_node_does_not_replay_old_history(open_log):
    _bus(open_log()).publish("/in", _P(n=1))
    bus = _bus(open_log())
    bus.register_node(node := Durable())
    await bus.spin(timeout=0.1)
    assert node.seen == []


async def test_parallel_durable_node_never_skips_a_slow_message(open_log):
    class Parallel(Durable):
        concurrency = 4

    bus = _bus(open_log())
    bus.register_node(first := Parallel(stop_at=1))
    for n in range(4):
        bus.publish("/in", _P(n=n))
    await bus.spin(timeout=0.2)
    assert first.seen == [0, 2, 3]

    bus = _bus(open_log())
    bus.register_node(second := Parallel())
    await bus.spin(timeout=0.1)
    assert 1 in second.seen  # 2 and 3 may run again: delivery is at-least-once


async def test_durable_node_that_exhausts_retries_moves_on(open_log):
    class Poisoned(Durable):
        async def on_message(self, msg):
            if msg.payload.n == 0:
                raise RuntimeError("bad message")
            await super().on_message(msg)

    for expected in ([1], []):
        bus = _bus(open_log())
        bus.register_node(node := Poisoned())
        if expected:
            bus.publish("/in", _P(n=0))
            bus.publish("/in", _P(n=1))
        await bus.spin(timeout=0.1)
        assert node.seen == expected


def test_durable_node_requires_a_durable_log():
    with pytest.raises(AgentBusError, match="SqliteLog"):
        _bus().register_node(Durable())


# ── traces ────────────────────────────────────────────────────────────────────


async def test_one_trace_covers_a_request_and_everything_it_causes(open_log):
    class Asker(Node):
        name = "asker"
        subscriptions = ["/in"]
        publications = ["/ask", "/out"]

        async def on_init(self, bus):
            self.bus = bus

        async def on_message(self, msg):
            await self.bus.request("/ask", _P(), reply_on="/reply", timeout=2)
            await self.bus.publish("/out", _P())

    class Answerer(Node):
        name = "answerer"
        subscriptions = ["/ask"]
        publications = ["/reply"]

        async def on_init(self, bus):
            self.bus = bus

        async def on_message(self, msg):
            await self.bus.publish("/reply", _P(), correlation_id=msg.correlation_id)

    topics = ["/in", "/ask", "/reply", "/out"]
    bus = MessageBus(socket_path=None, log_store=open_log())
    for name in topics:
        bus.register_topic(Topic[_P](name, retention=5))
    bus.register_node(Asker())
    bus.register_node(Answerer())
    bus.publish("/in", _P(), correlation_id="user-1")
    bus.publish("/in", _P())  # no correlation id: its own id starts the trace
    await bus.spin(until=lambda: len(bus.history("/out")) == 2, timeout=3)

    roots = ["user-1", bus.history("/in")[1].id]
    for name in topics:
        assert [m.trace_id for m in bus.history(name)] == roots
    # Request ids stay distinct so replies can't be mixed up, and the journal keeps the trace.
    assert bus.history("/ask")[0].correlation_id != "user-1"
    assert {m.trace_id for m in bus.replay(topic="/ask")} == set(roots)

    from agentbus.chat._commands import _cmd_trace

    for query in ("user-1", "/out"):
        trace = await _cmd_trace(bus, query)
        assert all(name in trace for name in topics)
