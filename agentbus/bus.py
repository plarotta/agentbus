import asyncio
import contextlib
import contextvars
import dataclasses
import heapq
import json
import logging
import os
import signal
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from uuid import uuid4

from agentbus.core import BusCore, CursorStore, Hook, LogStore, Sink
from agentbus.effects import Attempt, Effect, EffectKind, EffectLedger
from agentbus.errors import (
    AgentBusError,
    DuplicateNodeError,
    DuplicateTopicError,
    InDoubt,
    RequestTimeoutError,
    UndeclaredPublicationError,
    UndeclaredSubscriptionError,
)
from agentbus.introspection import (
    BusGraph,
    Edge,
    NodeInfo,
    NodeStats,
    SpinResult,
    TopicInfo,
)
from agentbus.logging_config import reset_correlation_id, set_correlation_id
from agentbus.message import Message
from agentbus.node import Node, NodeHandle, NodeState
from agentbus.node_queue import NodeQueue
from agentbus.schemas.system import (
    BackpressureEvent,
    ChannelStatus,
    Heartbeat,
    LifecycleEvent,
    TelemetryEvent,
)
from agentbus.topic import Topic, TopicIndex, _match_pattern

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_NODE_ERRORS = 10
HEARTBEAT_INTERVAL_DEFAULT = 30.0
INIT_TIMEOUT_DEFAULT = 30.0
MESSAGE_LOG_MAXLEN = 10_000
RETRY_BASE_DELAY = 0.05

# Trace of the message being handled, inherited by whatever the handler publishes.
_current_trace: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agentbus_trace_id", default=None
)
# The message being handled, shared by everything the handler starts.
_current_attempt: contextvars.ContextVar[Attempt | None] = contextvars.ContextVar(
    "agentbus_attempt", default=None
)


class _BusHandle:
    """Concrete BusHandle implementation given to nodes in on_init().

    Satisfies the BusHandle Protocol in node.py structurally. Holds a
    back-reference to the bus and the owning node's name so that publish()
    can enforce declared-publication checks and stamp source_node correctly.
    """

    def __init__(self, bus: "MessageBus", node_name: str) -> None:
        self._bus = bus
        self._node_name = node_name

    async def publish(self, topic: str, payload: Any, correlation_id: str | None = None) -> None:
        handle = self._bus._nodes.get(self._node_name)
        if handle is None:
            raise RuntimeError(f"Node {self._node_name!r} not found in bus")
        node = handle.node
        if not any(_match_pattern(p, topic) for p in node.publications):
            raise UndeclaredPublicationError(
                f"Node {self._node_name!r} cannot publish to {topic!r}: "
                f"not in declared publications {node.publications!r}"
            )
        handle.messages_published += 1
        # Handling a message again publishes the same ids, so that nodes further
        # along recognise work they have already done.
        attempt = self._attempt()
        self._bus.publish(
            topic,
            payload,
            source_node=self._node_name,
            correlation_id=correlation_id,
            message_id=attempt.next_id(topic) if attempt else None,
        )

    def _attempt(self) -> Attempt | None:
        attempt = _current_attempt.get()
        return attempt if attempt and attempt.node == self._node_name else None

    async def effect(
        self,
        fn: Callable[..., Any],
        args: dict[str, Any],
        *,
        kind: EffectKind = "write",
        key: str | None = None,
    ) -> Any:
        ledger = self._bus._effects
        attempt = self._attempt()
        if ledger is None:
            raise AgentBusError(
                "effect() needs a durable log: pass MessageBus(log_store=SqliteLog(path))"
            )
        if attempt is None:
            raise AgentBusError("effect() can only be used while handling a message")
        return await ledger.run(attempt, fn, args, kind, key)

    def state(self) -> Any:
        attempt = self._attempt()
        if attempt is None or attempt.state is None:
            raise AgentBusError(
                "state() needs agent_id() and agent_state on the node, and a message to handle"
            )
        return attempt.state

    async def request(
        self,
        topic: str,
        payload: Any,
        reply_on: str,
        *,
        timeout: float = 30.0,
    ) -> Message:
        attempt = self._attempt()
        cid = attempt.next_id(f"request\0{topic}") if attempt else str(uuid4())
        # After a restart, the reply to this request may already be in the log.
        store = self._bus._core._store
        if attempt and isinstance(store, CursorStore):
            reply = store.find_reply(reply_on, cid)
            if reply is not None:
                return reply
        # Shared if the same message happens to be handled twice at once.
        future: asyncio.Future[Message] = self._bus._pending_requests.setdefault(
            (reply_on, cid), asyncio.get_running_loop().create_future()
        )
        try:
            await self.publish(topic, payload, correlation_id=cid)
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except TimeoutError:
            raise RequestTimeoutError(
                f"Request on {topic!r} timed out after {timeout}s waiting on {reply_on!r}"
            ) from None
        finally:
            self._bus._pending_requests.pop((reply_on, cid), None)

    async def topic_history(self, topic: str, n: int = 10) -> list[Message]:
        t = self._bus._topics.get(topic)
        if t is None:
            return []
        return t.history(n)


class _LocalBusTarget:
    """LocalTarget adapter over a MessageBus: publishes through the full bus
    pipeline (so transport clients reach Topic nodes) and subscribes via the
    core. Satisfies transport.LocalTarget structurally.
    """

    def __init__(self, bus: "MessageBus") -> None:
        self._bus = bus

    @property
    def schemas(self) -> dict:
        return self._bus._registry

    def publish(self, msg: Message) -> Message | None:
        return self._bus.publish(
            msg.topic,
            msg.payload,
            source_node=msg.source_node,
            correlation_id=msg.correlation_id,
            reply_to=msg.reply_to,
        )

    def subscribe(self, pattern: str, sink: Sink) -> Callable[[], None]:
        return self._bus.subscribe(pattern, sink)

    def latest_offset(self) -> int:
        return self._bus.latest_offset()

    def replay(
        self, *, from_offset: int = 0, topic: str | None = None, limit: int | None = None
    ) -> "Iterator[Message]":
        return self._bus.replay(from_offset=from_offset, topic=topic, limit=limit)


class MessageBus:
    """Typed pub/sub message bus for LLM agent orchestration.

    Usage::

        bus = MessageBus()
        bus.register_topic(Topic[InboundChat]("/inbound/chat"))
        bus.register_node(PlannerNode())
        await bus.spin(max_messages=10)
    """

    def __init__(
        self,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_DEFAULT,
        message_log_maxlen: int = MESSAGE_LOG_MAXLEN,
        socket_path: str | None = "/tmp/agentbus.sock",
        log_store: "LogStore | None" = None,
    ) -> None:
        self._topics: dict[str, Topic] = {}
        self._topic_index = TopicIndex()
        self._nodes: dict[str, NodeHandle] = {}
        # Per-bus schema registry (topic name → model), populated by
        # register_topic. Kept bus-local rather than using the module-global
        # contracts.TOPIC_SCHEMAS so two live buses that reuse a topic name with
        # different schemas can't poison each other's validation.
        self._registry: dict[str, type] = {}
        # Layer-2 routing core: owns the log, the hook chain, and fan-out to
        # transport sinks. Node delivery still flows through Topic.put (for
        # per-topic backpressure); the core is the chokepoint for validation,
        # hooks, the log, and any attached transports. Pass a SqliteLog via
        # log_store for durable, resumable replay.
        self._core = BusCore(
            schemas=self._registry, log_maxlen=message_log_maxlen, log_store=log_store
        )
        self._message_log: deque[Message] = self._core.log
        self._effects: EffectLedger | None = getattr(self._core._store, "effects", None)
        self._running = False
        self._total_messages = 0
        self._start_time: float = 0.0
        self._heartbeat_interval = heartbeat_interval
        self._pending_requests: dict[tuple[str, str], asyncio.Future] = {}
        self._publishing_backpressure = False
        self._backlog_warned: set[tuple[str, int]] = set()
        self._socket_path = socket_path

        # Auto-register system topics
        self.register_topic(Topic[LifecycleEvent]("/system/lifecycle", retention=100))
        self.register_topic(Topic[Heartbeat]("/system/heartbeat", retention=1))
        self.register_topic(Topic[BackpressureEvent]("/system/backpressure"))
        self.register_topic(Topic[TelemetryEvent]("/system/telemetry", retention=50))
        self.register_topic(Topic[ChannelStatus]("/system/channels", retention=50))

    # ── Registration ──────────────────────────────────────────────────────────

    def register_topic(self, topic: Topic) -> None:
        """Register a topic. Raises DuplicateTopicError on name collision."""
        if topic.name in self._topics:
            raise DuplicateTopicError(f"Topic {topic.name!r} is already registered")
        self._topics[topic.name] = topic
        self._topic_index.add(topic)
        self._registry[topic.name] = topic.schema

    def register_node(self, node: Node) -> None:
        """Register a node, wiring its subscriptions and validating its publications.

        Raises DuplicateNodeError, UndeclaredSubscriptionError, or
        UndeclaredPublicationError as appropriate.
        """
        if node.name in self._nodes:
            raise DuplicateNodeError(f"Node {node.name!r} is already registered")

        store = self._core._store
        if (node.durable or node.agent_state) and not isinstance(store, CursorStore):
            raise AgentBusError(
                f"Node {node.name!r} is durable or has agent_state, which needs a durable log: "
                "pass MessageBus(log_store=SqliteLog(path))"
            )

        handle = NodeHandle(
            node,
            queue_size=node.queue_size,
            max_errors=MAX_CONSECUTIVE_NODE_ERRORS,
        )

        # Wire subscriptions — each matching topic gets a reference to this node's queue
        for pattern in node.subscriptions:
            matching = self._topic_index.match(pattern)
            if not matching:
                raise UndeclaredSubscriptionError(
                    f"Node {node.name!r} subscription {pattern!r} matches no registered topics"
                )
            for t in matching:
                t.add_subscriber(node.name, handle.queue)

        # Validate publications — every pattern must resolve to at least one topic
        for pattern in node.publications:
            if not self._topic_index.match(pattern):
                raise UndeclaredPublicationError(
                    f"Node {node.name!r} publication {pattern!r} matches no registered topics"
                )

        self._requeue_settled(handle)
        if node.durable and isinstance(store, CursorStore):
            cursor = store.load_cursor(node.name)
            if cursor is None:  # first registration: start from here, not from old history
                store.save_cursor(node.name, self.latest_offset())
            else:
                replays = [self.replay(from_offset=cursor, topic=p) for p in node.subscriptions]
                for msg in heapq.merge(*replays, key=lambda m: m.offset or 0):
                    if msg.offset != cursor:  # patterns can overlap
                        cursor = msg.offset
                        handle.queue.put_nowait(msg)

        self._nodes[node.name] = handle

    # ── Publishing ────────────────────────────────────────────────────────────

    def publish(
        self,
        topic_name: str,
        payload: Any,
        *,
        source_node: str = "_bus_",
        correlation_id: str | None = None,
        reply_to: str | None = None,
        message_id: str | None = None,
    ) -> Message:
        """Build a Message envelope, fan it out to subscribers, and return it.

        This is the bus-internal publish used by _BusHandle and the bus itself
        (heartbeat, lifecycle events). Nodes publish via BusHandle.publish().

        The envelope is routed through the BusCore first (registry validation →
        hook chain → append-to-log → fan-out to any attached transport sinks).
        If a hook blocks the message, it is *not* delivered to nodes and the
        original envelope is returned undelivered. Otherwise the (possibly
        hook-transformed) envelope is fanned out to node queues via Topic.put,
        which still owns per-topic backpressure.
        """
        topic = self._topics[topic_name]
        topic.validate_payload(payload)

        msg = Message(
            source_node=source_node,
            topic=topic_name,
            correlation_id=correlation_id,
            reply_to=reply_to,
            payload=payload,
        )
        msg_id = message_id or msg.id
        trace_id = _current_trace.get() or correlation_id or msg_id
        msg = msg.model_copy(update={"id": msg_id, "trace_id": trace_id})

        # Core: validate (registry) → hooks → append log → transport-sink fan-out.
        final = self._core.publish(msg)
        if final is None:
            # A hook blocked it: not logged, not delivered. Return the original
            # envelope so callers keep a Message return type; it simply never
            # reached any subscriber.
            return msg
        msg = final  # hooks may have transformed the envelope

        # Check if any pending request/reply future should be resolved
        if msg.correlation_id and (topic_name, msg.correlation_id) in self._pending_requests:
            future = self._pending_requests[(topic_name, msg.correlation_id)]
            if not future.done():
                future.set_result(msg)

        events = topic.put(msg)
        self._total_messages += 1

        for ev in events:
            if (ev.subscriber_node, ev.queue_size) not in self._backlog_warned:
                self._backlog_warned.add((ev.subscriber_node, ev.queue_size))
                logger.warning(
                    "Node %r is falling behind (%d messages waiting): %s.",
                    ev.subscriber_node,
                    ev.queue_size,
                    "new ones wait on disk"
                    if ev.policy == "spill"
                    else f"dropping messages from {topic_name!r}, see /system/backpressure",
                )

        # Publish backpressure events — guard against infinite recursion
        if events and not self._publishing_backpressure:
            self._publishing_backpressure = True
            try:
                for ev in events:
                    self.publish("/system/backpressure", ev, source_node="_bus_")
            finally:
                self._publishing_backpressure = False

        return msg

    # ── Layer-2 core delegation (hooks + transport sinks) ─────────────────────

    def add_hook(self, hook: Hook) -> Callable[[], None]:
        """Register a publish-time hook (policy / redaction / audit chokepoint).

        ``hook(msg) -> Message | None``: return the (possibly modified) message
        to pass it on, or None to block it. Returns a callable that removes the
        hook. Runs for every publish, before the message is logged or delivered.
        """
        return self._core.add_hook(hook)

    def subscribe(self, pattern: str, sink: Sink) -> Callable[[], None]:
        """Attach a transport/inspection sink to the core for a topic pattern.

        Returns an ``unsubscribe()`` callable. This is the seam transports use to
        receive every envelope accepted by the bus; in-process nodes use the
        Topic/queue path instead.
        """
        return self._core.subscribe(pattern, sink)

    def local_target(self) -> "_LocalBusTarget":
        """Return a ``LocalTarget`` adapter for in-process transport clients.

        Unlike attaching to the bare core, a client driving this target reaches
        in-process Topic nodes too, because its ``publish`` runs the full bus
        pipeline (validation → hooks → log → node fan-out → transport sinks).
        """
        return _LocalBusTarget(self)

    def latest_offset(self) -> int:
        """Highest log offset assigned so far (0 if none) — the resume cutover."""
        return self._core.latest_offset()

    def replay(
        self, *, from_offset: int = 0, topic: str | None = None, limit: int | None = None
    ) -> "Iterator[Message]":
        """Iterate logged messages with ``offset > from_offset`` (see BusCore.replay)."""
        return self._core.replay(from_offset=from_offset, topic=topic, limit=limit)

    # ── Message dispatch (shared by spin_once and _node_loop) ─────────────────

    async def _dispatch_message(self, handle: NodeHandle, msg: Message) -> bool:
        """Handle a message, unless it has to wait for its agent. Returns which."""
        offset = msg.offset or 0
        if offset not in handle.resumed:
            handle.take(offset)

        agent: str | None = None
        if handle.has_agents:
            try:
                agent = handle.node.agent_id(msg)
            except Exception as e:
                self._report_failure(handle, e)
                self._finish(handle, msg, None, None)
                return True
        if agent is not None and not handle.agents.enter(agent, msg):
            return False

        try:
            async with handle.semaphore:
                token = set_correlation_id(msg.correlation_id)
                trace_token = _current_trace.set(msg.trace_id)
                try:
                    # Not finished if cancelled, so a durable node sees it again.
                    await self._handle(handle, msg, agent)
                finally:
                    handle.messages_received += 1
                    reset_correlation_id(token)
                    _current_trace.reset(trace_token)
        finally:
            if agent is not None:
                following = handle.agents.leave(agent)
                if following is not None:
                    handle.queue.put_front(following)
        return True

    async def _handle(self, handle: NodeHandle, msg: Message, agent: str | None) -> None:
        name = handle.node.name
        store = self._core._store
        if agent is not None and isinstance(store, CursorStore):
            if store.agents.is_finished(name, msg.id):
                self._finish(handle, msg, None, None)
                return
            waiting_for = store.effects.blocking(name, agent)
            if waiting_for is not None:  # keep the agent's messages in order
                store.effects.hold(name, msg.offset or 0, waiting_for, agent)
                self._finish(handle, msg, agent, None, held=True)
                return

        for retry in range(handle.node.max_retries + 1):
            attempt = Attempt(name, msg.id, msg.offset or 0)
            token = _current_attempt.set(attempt)
            try:
                if handle.node.agent_state and agent is not None and isinstance(store, CursorStore):
                    saved = store.agents.load(name, agent)
                    attempt.state = handle.node.agent_state.model_validate_json(saved or "{}")
                await handle.node.on_message(msg)
                state = attempt.state.model_dump_json() if attempt.state else None
                handle.error_breaker.record_success()
                self._finish(handle, msg, agent, state)
                return
            except Exception as e:
                unfinished = self._effects.unfinished(attempt) if self._effects else []
                in_doubt = isinstance(e, InDoubt) or any(
                    u.kind == "write" or u.state == "conflict" for u in unfinished
                )
                if not isinstance(e, InDoubt):
                    handle.errors += 1
                    # One node can be thousands of agents, so don't stop them all.
                    if agent is None:
                        handle.error_breaker.record_failure()
                can_retry = retry < handle.node.max_retries and not handle.error_breaker.is_open
                if can_retry and not in_doubt:
                    logger.warning("Node %r on_message error, retrying: %s", name, e)
                    await asyncio.sleep(RETRY_BASE_DELAY * 2**retry)
                    continue
                held = self._effects is not None and (in_doubt or bool(unfinished))
                if self._effects and held:
                    key = e.key if isinstance(e, InDoubt) else unfinished[0].key
                    self._effects.hold(name, msg.offset or 0, key, agent)
                    logger.warning(
                        "Node %r: message %s is held until the action %s is settled with "
                        "bus.mark_done() or bus.mark_not_done().",
                        name,
                        msg.id,
                        key,
                    )
                self._report_failure(handle, e, held=held)
                self._finish(handle, msg, agent, None, held=held)
                if handle.error_breaker.is_open:
                    handle.state = NodeState.ERROR
                return
            finally:
                _current_attempt.reset(token)

    def _report_failure(self, handle: NodeHandle, e: Exception, *, held: bool = False) -> None:
        name = handle.node.name
        logger.error("Node %r on_message error: %s", name, e)
        self.publish(
            "/system/lifecycle",
            LifecycleEvent(node=name, event="held" if held else "error", error=str(e)),
        )

    def _finish(
        self,
        handle: NodeHandle,
        msg: Message,
        agent: str | None,
        state: str | None,
        *,
        held: bool = False,
    ) -> None:
        """Record that a node is done with a message, and how far it has got."""
        offset = msg.offset or 0
        resumed = offset in handle.resumed
        cursor: int | None = None
        if resumed:  # older than the cursor, which must not move back
            handle.resumed.discard(offset)
        else:
            cursor = handle.finish(offset)
            if not handle.node.durable or cursor == handle.saved_cursor:
                cursor = None

        store = self._core._store
        if not isinstance(store, CursorStore):
            return
        if agent is not None and not held:
            store.agents.finish(handle.node.name, agent, msg, state=state, cursor=cursor)
        else:
            if resumed and not held:
                store.effects.release(handle.node.name, offset)
            if cursor is not None:
                store.save_cursor(handle.node.name, cursor)
        if cursor is not None:
            handle.saved_cursor = cursor

    # ── Actions in doubt ──────────────────────────────────────────────────────

    def in_doubt(self) -> list[Effect]:
        """Actions that may or may not have happened, for someone to check."""
        return self._effects.in_doubt() if self._effects else []

    def mark_done(self, key: str, result: Any = None) -> None:
        """Settle an action in doubt: it happened, and returned ``result``.

        The held message is then handled again, with ``result`` in place of the
        action.
        """
        self._settle(lambda ledger: ledger.mark_done(key, result))

    def mark_not_done(self, key: str) -> None:
        """Settle an action in doubt: it did not happen, so it may run again."""
        self._settle(lambda ledger: ledger.mark_not_done(key))

    def _settle(self, settle: Callable[[EffectLedger], None]) -> None:
        if self._effects is None:
            raise AgentBusError("This bus has no effect ledger")
        settle(self._effects)
        for handle in self._nodes.values():
            self._requeue_settled(handle)

    def _requeue_settled(self, handle: NodeHandle) -> None:
        """Queue held messages whose doubt has been settled."""
        offsets = self._effects.settled_messages(handle.node.name) if self._effects else []
        for offset in offsets:
            if offset not in handle.resumed:
                for msg in self.replay(from_offset=offset - 1, limit=1):
                    handle.resumed.add(offset)
                    handle.queue.put_nowait(msg)

    # ── spin_once ─────────────────────────────────────────────────────────────

    async def spin_once(self, timeout: float = 5.0) -> Message | None:
        """Process exactly one queued message across all registered nodes.

        Primary testing primitive. Works regardless of whether spin() has been
        called — nodes do not need to be in RUNNING state.

        Returns the processed message, or None if no message arrives within timeout.
        """
        handles = [h for h in self._nodes.values() if h.state != NodeState.ERROR]
        if not handles:
            return None

        # Fast path: check for immediately available messages
        for h in handles:
            try:
                while True:
                    msg = h.queue.get_nowait()
                    if await self._dispatch_message(h, msg):
                        return msg
            except asyncio.QueueEmpty:
                pass

        # Slow path: wait for the first message to arrive
        async def _get(h: NodeHandle) -> tuple[NodeHandle, Message]:
            return (h, await h.queue.get())

        tasks = [asyncio.create_task(_get(h)) for h in handles]
        try:
            done, pending = await asyncio.wait(
                tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            raise

        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if not done:
            return None

        handle, msg = (next(iter(done))).result()
        await self._dispatch_message(handle, msg)
        return msg

    # ── spin ──────────────────────────────────────────────────────────────────

    async def spin(
        self,
        until: Callable[[], bool] | None = None,
        max_messages: int | None = None,
        timeout: float | None = None,
        *,
        drain_timeout: float = 0.0,
        install_signal_handlers: bool = False,
    ) -> SpinResult:
        """Run the bus through its four lifecycle phases and return a SpinResult.

        Termination:
          - ``until``: stop when the callable returns True (checked after each message)
          - ``max_messages``: stop after this many messages are processed
          - ``timeout``: stop after this many seconds (wall clock)
          - No args: run until cancelled (e.g. KeyboardInterrupt / asyncio.CancelledError)

        Graceful shutdown:
          - ``drain_timeout``: after shutdown is initiated, wait up to this many
            seconds for node loops to finish processing queued messages before
            force-cancelling them. Default 0.0 (cancel immediately — matches
            pre-2.0 behavior; best for tests and bounded runs).
          - ``install_signal_handlers``: if True, wire SIGTERM/SIGINT to trigger
            a graceful stop. A second signal escalates to immediate cancel.
            Default False so tests and library embedders don't fight the host
            application for signals. Long-running daemons (`agentbus launch`)
            set this to True.
        """
        start_ts = time.monotonic()

        # ── VALIDATION ────────────────────────────────────────────────────────
        self._validate()

        # ── INIT ──────────────────────────────────────────────────────────────
        await self._init_phase()
        self._start_time = time.monotonic()

        # ── SPIN ──────────────────────────────────────────────────────────────
        self._running = True
        stop_event = asyncio.Event()
        processed: list[int] = [0]  # mutable int for asyncio tasks to share
        active: list[int] = [0]  # messages being handled right now
        signals_received: list[int] = [0]  # 0 = none, 1 = graceful, 2+ = escalate

        async def _node_loop(handle: NodeHandle) -> None:
            while handle.state != NodeState.ERROR:
                # Idle loops wait here without polling until shutdown cancels them.
                msg = await handle.queue.get()
                if handle.state == NodeState.ERROR:
                    return  # type: ignore[unreachable]  # tripped while waiting

                active[0] += 1
                try:
                    handled = await self._dispatch_message(handle, msg)
                finally:
                    active[0] -= 1
                if not handled:
                    continue
                processed[0] += 1

                if max_messages is not None and processed[0] >= max_messages:
                    stop_event.set()
                    return
                if until is not None and until():
                    stop_event.set()
                    return

        # Short-circuit: max_messages=0 means process nothing
        if max_messages is not None and max_messages == 0:
            stop_event.set()

        bounded = False  # stopped by max_messages or until, not from outside

        def _busy() -> bool:
            if active[0]:
                return True
            return not bounded and any(
                h.queue.qsize() for h in self._nodes.values() if h.state == NodeState.RUNNING
            )

        async def _drain() -> None:
            while _busy() and not all(t.done() for t in loop_tasks):
                await asyncio.sleep(0.01)

        loop_tasks = [
            asyncio.create_task(_node_loop(h))
            for h in self._nodes.values()
            if h.state == NodeState.RUNNING
            for _ in range(h.max_in_flight)
        ]

        heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        socket_task = (
            asyncio.create_task(self._socket_server(self._socket_path))
            if self._socket_path is not None
            else None
        )

        handled_signals = self._install_signal_handlers(
            enabled=install_signal_handlers,
            stop_event=stop_event,
            loop_tasks=loop_tasks,
            signals_received=signals_received,
        )

        # Wait for a termination condition
        try:
            if timeout is not None:
                await asyncio.wait_for(stop_event.wait(), timeout=timeout)
            else:
                await stop_event.wait()
            bounded = signals_received[0] == 0
        except TimeoutError:
            pass  # timeout elapsed — proceed to shutdown
        except asyncio.CancelledError:
            self._running = False
            for t in (*loop_tasks, heartbeat_task, *([socket_task] if socket_task else [])):
                t.cancel()
            self._remove_signal_handlers(handled_signals)
            raise

        # ── SHUTDOWN ──────────────────────────────────────────────────────────
        self._running = False
        stop_event.set()

        # Drain: let nodes finish queued messages, and any those lead to, before
        # cancelling. With drain_timeout=0 (the default), cancel straight away.
        if drain_timeout > 0 and signals_received[0] < 2:
            try:
                await asyncio.wait_for(_drain(), timeout=drain_timeout)
            except TimeoutError:
                logger.warning(
                    "drain_timeout (%.1fs) elapsed — cancelling %d running handler(s)",
                    drain_timeout,
                    active[0],
                )
        for t in loop_tasks:
            t.cancel()
        await asyncio.gather(*loop_tasks, return_exceptions=True)

        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)

        if socket_task is not None:
            socket_task.cancel()
            await asyncio.gather(socket_task, return_exceptions=True)

        self._remove_signal_handlers(handled_signals)

        await self._shutdown_phase()

        duration = time.monotonic() - start_ts
        per_node = {
            name: NodeStats(
                messages_received=h.messages_received,
                messages_published=h.messages_published,
                errors=h.errors,
            )
            for name, h in self._nodes.items()
        }
        return SpinResult(
            messages_processed=processed[0],
            duration_s=duration,
            per_node=per_node,
        )

    # ── Signal handling ──────────────────────────────────────────────────────

    def _install_signal_handlers(
        self,
        *,
        enabled: bool,
        stop_event: asyncio.Event,
        loop_tasks: list[asyncio.Task],
        signals_received: list[int],
    ) -> list[int]:
        """Install SIGTERM/SIGINT handlers. Returns the list actually installed.

        First signal: set stop_event → cooperative drain.
        Second signal: cancel loop tasks immediately.
        """
        if not enabled:
            return []

        loop = asyncio.get_running_loop()
        handled: list[int] = []

        def _on_signal(sig: int) -> None:
            signals_received[0] += 1
            count = signals_received[0]
            if count == 1:
                logger.info("received signal %s — initiating graceful shutdown", sig)
            else:
                logger.warning(
                    "received signal %s again (count=%d) — escalating to immediate cancel",
                    sig,
                    count,
                )
                for t in loop_tasks:
                    if not t.done():
                        t.cancel()
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _on_signal, sig)
                handled.append(sig)
            except (NotImplementedError, ValueError, RuntimeError):
                # NotImplementedError: Windows.
                # ValueError / RuntimeError: not on the main thread (asyncio
                # wraps set_wakeup_fd's ValueError into RuntimeError on 3.12+).
                pass
        return handled

    def _remove_signal_handlers(self, sigs: list[int]) -> None:
        if not sigs:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for sig in sigs:
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(sig)

    # ── Socket server ─────────────────────────────────────────────────────────

    async def _socket_server(self, path: str) -> None:
        """Serve introspection commands over a Unix domain socket.

        Protocol: newline-delimited JSON. Each request is a JSON object with a
        "cmd" key. Responses are single JSON lines, except for "echo" which
        streams one line per message until the client disconnects or the
        requested count is reached.

        Commands: topics, nodes, node_info, graph, history, echo
        """
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)

        def _encode(data: object) -> bytes:
            return (json.dumps(data) + "\n").encode()

        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        req = json.loads(line)
                    except json.JSONDecodeError:
                        writer.write(_encode({"error": "invalid JSON"}))
                        await writer.drain()
                        continue

                    cmd = req.get("cmd", "")
                    if cmd == "topics":
                        writer.write(_encode([dataclasses.asdict(t) for t in self.topics()]))
                    elif cmd == "nodes":
                        writer.write(_encode([dataclasses.asdict(n) for n in self.nodes()]))
                    elif cmd == "node_info":
                        name = req.get("name")
                        for n_info in self.nodes():
                            if n_info.name == name:
                                writer.write(_encode(dataclasses.asdict(n_info)))
                                break
                        else:
                            writer.write(_encode({"error": f"node {name!r} not found"}))
                    elif cmd == "graph":
                        writer.write(_encode(dataclasses.asdict(self.graph())))
                    elif cmd == "history":
                        t_name = req.get("topic", "")
                        n = req.get("n", 10)
                        msgs = self.history(t_name, n)
                        writer.write(_encode([json.loads(m.model_dump_json()) for m in msgs]))
                    elif cmd == "echo":
                        t_name = req.get("topic", "")
                        n = req.get("n")

                        async def _stream(_t: str = t_name, _n: int | None = n) -> None:
                            async for msg in self.echo(_t, n=_n):
                                try:
                                    writer.write(_encode(json.loads(msg.model_dump_json())))
                                    await writer.drain()
                                except Exception:
                                    return

                        stream_task = asyncio.create_task(_stream())
                        disconnect_task = asyncio.create_task(reader.read(1))
                        _done, pending = await asyncio.wait(
                            {stream_task, disconnect_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for pt in pending:
                            pt.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        return  # close connection after streaming ends
                    else:
                        writer.write(_encode({"error": f"unknown command: {cmd!r}"}))
                    await writer.drain()
            except Exception as exc:
                logger.debug("Socket client error: %s", exc)
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_unix_server(handle_client, path=path)
        try:
            async with server:
                await server.serve_forever()
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    # ── Internal phases ───────────────────────────────────────────────────────

    def _validate(self) -> None:
        """VALIDATION phase: log warnings for topology issues, never raise."""
        node_publishers: set[str] = set()
        node_subscribers: set[str] = set()

        for handle in self._nodes.values():
            node = handle.node
            for p in node.publications:
                node_publishers.update(t.name for t in self._topic_index.match(p))
            for p in node.subscriptions:
                node_subscribers.update(t.name for t in self._topic_index.match(p))

        for name, _topic in self._topics.items():
            if name.startswith("/system/"):
                continue  # bus-owned — skip
            has_subs = name in node_subscribers
            has_pubs = name in node_publishers
            if not has_subs and not has_pubs:
                logger.warning("Orphan topic %r: no subscribers and no publishers", name)
            elif not has_subs:
                logger.warning("Topic %r has no subscribers", name)
            elif not has_pubs:
                logger.warning("Topic %r has no publishers", name)

    async def _init_phase(self) -> None:
        """INIT phase: call on_init() on all nodes in parallel, handle failures."""

        async def _init_one(handle: NodeHandle) -> None:
            bus_handle = _BusHandle(self, handle.node.name)
            try:
                await asyncio.wait_for(
                    handle.node.on_init(bus_handle), timeout=INIT_TIMEOUT_DEFAULT
                )
                handle.state = NodeState.RUNNING
                self.publish(
                    "/system/lifecycle",
                    LifecycleEvent(node=handle.node.name, event="started"),
                )
            except TimeoutError:
                handle.state = NodeState.ERROR
                self.publish(
                    "/system/lifecycle",
                    LifecycleEvent(
                        node=handle.node.name,
                        event="init_failed",
                        error="on_init timed out",
                    ),
                )
            except Exception as e:
                handle.state = NodeState.ERROR
                self.publish(
                    "/system/lifecycle",
                    LifecycleEvent(
                        node=handle.node.name,
                        event="init_failed",
                        error=str(e),
                    ),
                )

        await asyncio.gather(
            *[_init_one(h) for h in self._nodes.values()],
            return_exceptions=True,
        )

    async def _shutdown_phase(self) -> None:
        """SHUTDOWN phase: call on_shutdown() on all nodes, publish lifecycle events."""

        async def _shutdown_one(handle: NodeHandle) -> None:
            try:
                await asyncio.wait_for(handle.node.on_shutdown(), timeout=10.0)
            except Exception as e:
                logger.error("Node %r shutdown error: %s", handle.node.name, e)
            finally:
                handle.state = NodeState.STOPPED
                self.publish(
                    "/system/lifecycle",
                    LifecycleEvent(node=handle.node.name, event="stopped"),
                )

        await asyncio.gather(
            *[
                _shutdown_one(h)
                for h in self._nodes.values()
                if h.state in (NodeState.RUNNING, NodeState.ERROR)
            ],
            return_exceptions=True,
        )

    async def _heartbeat_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._heartbeat_interval)
            if not self._running:
                break  # type: ignore[unreachable]  # flipped concurrently during sleep
            uptime = time.monotonic() - self._start_time
            self.publish(
                "/system/heartbeat",
                Heartbeat(
                    uptime_s=uptime,
                    node_count=len(self._nodes),
                    topic_count=len(self._topics),
                    total_messages=self._total_messages,
                    messages_per_second=self._total_messages / max(uptime, 1.0),
                    node_states={n: h.state.value for n, h in self._nodes.items()},
                    queue_depths={
                        n: h.queue.qsize() + h.agents.waiting for n, h in self._nodes.items()
                    },
                ),
            )

    # ── Introspection ─────────────────────────────────────────────────────────

    def topics(self) -> list[TopicInfo]:
        return [
            TopicInfo(
                name=t.name,
                schema_name=t.schema.__name__,
                retention=t.retention,
                subscriber_count=len(t._subscribers),
                message_count=len(t._buffer),
                queue_depths={n: q.qsize() for n, q in t._subscribers.items()},
            )
            for t in self._topics.values()
        ]

    def nodes(self) -> list[NodeInfo]:
        return [
            NodeInfo(
                name=h.node.name,
                state=h.state.value,
                concurrency=h.node.concurrency,
                concurrency_mode=h.node.concurrency_mode,
                subscriptions=list(h.node.subscriptions),
                publications=list(h.node.publications),
                messages_received=h.messages_received,
                messages_published=h.messages_published,
                errors=h.errors,
            )
            for h in self._nodes.values()
        ]

    def graph(self) -> BusGraph:
        node_infos = self.nodes()
        topic_infos = self.topics()
        edges: list[Edge] = []
        for h in self._nodes.values():
            for p in h.node.subscriptions:
                for t in self._topic_index.match(p):
                    edges.append(Edge(node=h.node.name, topic=t.name, direction="sub"))
            for p in h.node.publications:
                for t in self._topic_index.match(p):
                    edges.append(Edge(node=h.node.name, topic=t.name, direction="pub"))
        return BusGraph(nodes=node_infos, topics=topic_infos, edges=edges)

    def history(self, topic: str, n: int = 10) -> list[Message]:
        """Return the last N messages from a topic's retention buffer.

        Returns an empty list if the topic doesn't exist or has retention=0.
        """
        t = self._topics.get(topic)
        if t is None:
            return []
        return t.history(n)

    async def wait_for(
        self,
        topic: str,
        predicate: Callable[[Message], bool],
        timeout: float,
    ) -> Message:
        """Block until a message satisfying predicate arrives on topic.

        Raises RequestTimeoutError if no matching message arrives within timeout,
        or if the topic is not registered.
        """
        t = self._topics.get(topic)
        if t is None:
            raise RequestTimeoutError(f"Topic {topic!r} is not registered")

        temp_name = f"_wait_{uuid4().hex[:8]}"
        temp_queue = NodeQueue()
        t.add_subscriber(temp_name, temp_queue)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise RequestTimeoutError(f"wait_for on {topic!r} timed out after {timeout}s")
                try:
                    msg = await asyncio.wait_for(temp_queue.get(), timeout=remaining)
                except TimeoutError:
                    raise RequestTimeoutError(
                        f"wait_for on {topic!r} timed out after {timeout}s"
                    ) from None
                if predicate(msg):
                    return msg
        finally:
            t.remove_subscriber(temp_name)

    async def echo(
        self,
        topic: str,
        n: int | None = None,
        filter: Callable[[Message], bool] | None = None,
    ) -> AsyncIterator[Message]:
        """Tap a topic's live message stream, yielding messages as they arrive.

        Adds a temporary subscriber for the duration of iteration. Yields at
        most n messages (None = unlimited). Only yields messages that satisfy
        filter (None = no filter).

        The async generator is cancellable — the temporary subscriber is always
        removed on exit, including on cancellation.
        """
        t = self._topics.get(topic)
        if t is None:
            return

        temp_name = f"_echo_{uuid4().hex[:8]}"
        temp_queue = NodeQueue()
        t.add_subscriber(temp_name, temp_queue)

        count = 0
        try:
            while n is None or count < n:
                try:
                    msg = await asyncio.wait_for(temp_queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
                if filter is None or filter(msg):
                    yield msg
                    count += 1
        finally:
            t.remove_subscriber(temp_name)
