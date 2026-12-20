"""The effect ledger: what may run again, what must not, and who decides."""

import asyncio

import pytest
from pydantic import BaseModel

from agentbus import EffectNotDone, InDoubt, MessageBus, Node, SqliteLog, Topic
from agentbus.errors import AgentBusError


class Order(BaseModel):
    n: int = 0


class Receipt(BaseModel):
    amount: int


class Payments:
    """The outside world: records what really happened."""

    def __init__(self) -> None:
        self.charges: list[int] = []
        self.keys: list[str] = []
        self.fail_with: list[Exception] = []

    async def charge(self, amount: int) -> Receipt:
        self.charges.append(amount)
        await asyncio.sleep(0)
        if self.fail_with:
            raise self.fail_with.pop(0)
        return Receipt(amount=amount)

    def charge_with_key(self, amount: int, idempotency_key: str) -> Receipt:
        self.keys.append(idempotency_key)
        if self.fail_with:
            raise self.fail_with.pop(0)
        return Receipt(amount=amount)


class Shop(Node):
    """Runs ``work`` for each order, then records what it returned."""

    name = "shop"
    subscriptions = ["/orders"]
    publications = ["/next"]
    durable = True

    def __init__(self, work, **attrs) -> None:
        self.work = work
        self.results: list = []
        for name, value in attrs.items():
            setattr(self, name, value)

    async def on_init(self, bus):
        self.bus = bus

    async def on_message(self, msg):
        self.results.append(await self.work(self.bus, msg))


@pytest.fixture
def pay():
    return Payments()


@pytest.fixture
def open_bus(tmp_path):
    """Open a bus on the same journal each time, as a restarted process would."""
    logs = []

    def _open(*nodes: Node) -> MessageBus:
        logs.append(SqliteLog(tmp_path / "journal.db"))
        bus = MessageBus(socket_path=None, log_store=logs[-1])
        for name in ("/orders", "/next"):
            bus.register_topic(Topic[Order](name))
        for node in nodes:
            bus.register_node(node)
        return bus

    yield _open
    for log in logs:
        log.close()


def _events(bus: MessageBus) -> list[str]:
    return [m.payload.event for m in bus.history("/system/lifecycle", 50)]


# ── Finished actions ──────────────────────────────────────────────────────────


async def test_finished_action_is_not_repeated_by_a_retry(open_bus, pay):
    tries = 0

    async def work(bus, msg):
        nonlocal tries
        receipt = await bus.effect(pay.charge, {"amount": 10})
        tries += 1
        if tries == 1:
            raise RuntimeError("after the charge")
        return receipt

    bus = open_bus(shop := Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert tries == 2
    assert pay.charges == [10]
    assert shop.results == [Receipt(amount=10)]  # typed, as if it had just run


async def test_identical_calls_each_run_once(open_bus, pay):
    tries = 0

    async def work(bus, msg):
        nonlocal tries
        await asyncio.gather(*(bus.effect(pay.charge, {"amount": a}) for a in (10, 10, 20)))
        tries += 1
        if tries == 1:
            raise RuntimeError
        await bus.effect(pay.charge, {"amount": 10})  # a third one, new this time

    bus = open_bus(Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert pay.charges == [10, 10, 20, 10]
    assert bus.in_doubt() == []


async def test_reads_are_recorded_so_a_retry_decides_the_same_way(open_bus, pay):
    prices = iter([10, 99])

    def price() -> int:
        return next(prices)

    async def work(bus, msg):
        amount = await bus.effect(price, {}, kind="read")
        await bus.effect(pay.charge, {"amount": amount})
        if next(prices, None):  # fails on the first attempt only
            raise RuntimeError
        return amount

    bus = open_bus(shop := Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert (pay.charges, shop.results) == ([10], [10])


async def test_custom_key_covers_different_messages(open_bus, pay):
    async def work(bus, msg):
        return await bus.effect(pay.charge, {"amount": 10}, key="order-17")

    bus = open_bus(shop := Shop(work, concurrency=4))
    for _ in range(4):
        bus.publish("/orders", Order())
    await bus.spin(max_messages=4, timeout=5)
    assert pay.charges == [10]
    assert shop.results == [Receipt(amount=10)] * 4


async def test_next_node_recognises_a_message_published_twice(open_bus, pay):
    tries = 0

    async def work(bus, msg):
        nonlocal tries
        tries += 1
        await bus.publish("/next", Order())
        if tries == 1:
            raise RuntimeError("after publishing")

    async def charge(bus, msg):
        return await bus.effect(pay.charge, {"amount": 10})

    last = Shop(charge, name="last", subscriptions=["/next"], publications=[])
    bus = open_bus(Shop(work, max_retries=1), last)
    bus.publish("/orders", Order())
    await bus.spin(max_messages=3, timeout=5)
    assert len(last.results) == 2
    assert pay.charges == [10]


# ── Unknown outcomes ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("happened", [True, False])
async def test_failed_write_is_held_until_settled(open_bus, pay, happened):
    async def work(bus, msg):
        return await bus.effect(pay.charge, {"amount": 10})

    pay.fail_with = [TimeoutError("no answer")]
    bus = open_bus(shop := Shop(work, max_retries=3))
    bus.publish("/orders", Order(n=1))
    bus.publish("/orders", Order(n=2))
    await bus.spin(max_messages=2, timeout=5)
    assert pay.charges == [10, 10]  # once per order: the first was not retried
    assert len(shop.results) == 1  # and the second order was not blocked
    assert "held" in _events(bus)

    # The doubt survives a restart, and does not run by itself.
    bus = open_bus(shop := Shop(work))
    await bus.spin(timeout=0.1)
    (doubt,) = bus.in_doubt()
    assert (doubt.tool, doubt.args) == ("Payments.charge", '{"amount": 10}')
    assert "no answer" in doubt.error
    assert shop.results == []

    if happened:
        bus.mark_done(doubt.key, Receipt(amount=10))
    else:
        bus.mark_not_done(doubt.key)
    await bus.spin(max_messages=1, timeout=5)
    assert shop.results == [Receipt(amount=10)]
    assert len(pay.charges) == (2 if happened else 3)

    bus = open_bus(shop := Shop(work))  # nothing is left over
    await bus.spin(timeout=0.1)
    assert (shop.results, bus.in_doubt()) == ([], [])


async def test_handler_cannot_retry_an_unknown_write_by_catching_the_error(open_bus, pay):
    async def work(bus, msg):
        for amount in (10, 10, 12):  # as a model told "tool failed" might
            try:
                return await bus.effect(pay.charge, {"amount": amount})
            except (TimeoutError, InDoubt) as e:
                error = e
        raise error

    pay.fail_with = [TimeoutError()]
    bus = open_bus(Shop(work))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert pay.charges == [10]
    assert len(bus.in_doubt()) == 1


async def test_write_that_certainly_failed_may_be_retried(open_bus, pay):
    async def work(bus, msg):
        return await bus.effect(pay.charge, {"amount": 10})

    pay.fail_with = [EffectNotDone("card declined")]
    bus = open_bus(shop := Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert len(shop.results) == 1
    assert bus.in_doubt() == []


async def test_idempotent_action_is_retried_with_the_same_key(open_bus, pay):
    async def work(bus, msg):
        return await bus.effect(pay.charge_with_key, {"amount": 10}, kind="idempotent")

    pay.fail_with = [TimeoutError(), TimeoutError()]
    bus = open_bus(shop := Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert shop.results == []  # out of retries, so someone has to look
    (doubt,) = bus.in_doubt()

    bus.mark_not_done(doubt.key)
    await bus.spin(max_messages=1, timeout=5)
    assert shop.results == [Receipt(amount=10)]
    assert len(pay.keys) == 3
    assert len(set(pay.keys)) == 1


@pytest.mark.parametrize("accept", [True, False])
async def test_changed_decision_is_held_instead_of_acting_twice(open_bus, pay, accept):
    amounts = iter([10, 12, 12])
    tries = 0

    async def work(bus, msg):  # a model that answers differently the second time
        nonlocal tries
        receipt = await bus.effect(pay.charge, {"amount": next(amounts)})
        tries += 1
        if tries == 1:
            raise RuntimeError
        return receipt

    bus = open_bus(shop := Shop(work, max_retries=1))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert pay.charges == [10]
    (doubt,) = bus.in_doubt()
    assert (doubt.state, doubt.args, doubt.wanted_args) == (
        "conflict",
        '{"amount": 10}',
        '{"amount": 12}',
    )
    if accept:
        bus.mark_done(doubt.key, Receipt(amount=10))
    else:
        bus.mark_not_done(doubt.key)
    await bus.spin(max_messages=1, timeout=5)
    assert pay.charges == ([10] if accept else [10, 12])
    assert len(shop.results) == 1


# ── Refusals and upkeep ───────────────────────────────────────────────────────


async def test_unrecordable_result_is_refused_before_acting(open_bus):
    ran = []

    def send() -> asyncio.Queue:
        ran.append(1)
        return asyncio.Queue()

    async def work(bus, msg):
        await bus.effect(send, {})

    bus = open_bus(Shop(work))
    bus.publish("/orders", Order())
    await bus.spin(max_messages=1, timeout=5)
    assert ran == []
    assert bus.in_doubt() == []


async def test_effect_needs_a_durable_log_and_a_message(open_bus, pay):
    errors = []

    class Early(Shop):
        async def on_init(self, bus):
            try:
                await bus.effect(pay.charge, {"amount": 1})
            except AgentBusError as e:
                errors.append(str(e))

    await open_bus(Early(None)).spin(timeout=0.05)
    bus = MessageBus(socket_path=None)
    for name in ("/orders", "/next"):
        bus.register_topic(Topic[Order](name))
    bus.register_node(Early(None, durable=False))
    await bus.spin(timeout=0.05)
    assert ["while handling a message" in errors[0], "SqliteLog" in errors[1]] == [True, True]
    assert pay.charges == []


async def test_prune_keeps_what_held_messages_need(open_bus, pay):
    async def work(bus, msg):
        await bus.effect(pay.charge, {"amount": 1}, key=f"order-{msg.payload.n}")
        return await bus.effect(pay.charge, {"amount": 10 + msg.payload.n})

    bus = open_bus(shop := Shop(work))
    bus.publish("/orders", Order(n=1))
    await bus.spin(max_messages=1, timeout=5)
    pay.charge = _failing_on(pay, 12)
    bus.publish("/orders", Order(n=2))
    await bus.spin(max_messages=1, timeout=5)
    log = bus._core._store
    log.prune(before_offset=log.latest_offset() + 1)
    kept = log._conn.execute("SELECT key FROM effects WHERE state = 'done'").fetchall()
    assert kept == [("order-1",), ("order-2",)]

    bus.mark_done(bus.in_doubt()[0].key, Receipt(amount=12))
    await bus.spin(max_messages=1, timeout=5)
    assert shop.results == [Receipt(amount=11), Receipt(amount=12)]


def _failing_on(pay, bad):
    original = pay.charge

    async def charge(amount: int) -> Receipt:
        if amount == bad:
            raise TimeoutError
        return await original(amount)

    charge.__qualname__ = "Payments.charge"
    return charge


async def test_settling_an_old_message_does_not_move_progress_back(open_bus, pay):
    async def work(bus, msg):
        if msg.payload.n == 0:
            await bus.effect(pay.charge, {"amount": 10})

    pay.fail_with = [TimeoutError()]
    bus = open_bus(Shop(work))
    for n in range(5):
        bus.publish("/orders", Order(n=n))
    await bus.spin(max_messages=5, timeout=5)
    store = bus._core._store
    before = store.load_cursor("shop")
    bus.mark_not_done(bus.in_doubt()[0].key)
    await bus.spin(max_messages=1, timeout=5)
    assert store.load_cursor("shop") == before


def test_only_actions_in_doubt_can_be_settled(open_bus):
    with pytest.raises(AgentBusError, match="nope"):
        open_bus().mark_done("nope")


# ── Crashes ───────────────────────────────────────────────────────────────────


def test_killing_the_process_at_any_step_never_repeats_or_loses_a_charge():
    from tests.crash.check import PYTHON, check_all

    runs, asked = check_all(PYTHON)
    assert runs > 20
    assert 0 < asked < runs  # only the steps around the charge itself are unknowable
