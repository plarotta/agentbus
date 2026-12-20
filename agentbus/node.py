import asyncio
import enum
import heapq
import logging
from abc import ABC
from collections.abc import Callable
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from agentbus.agents import AgentQueues
from agentbus.effects import EffectKind
from agentbus.message import Message
from agentbus.node_queue import NodeQueue
from agentbus.utils import CircuitBreaker

_DEFAULT_MAX_ERRORS = 10
_DEFAULT_QUEUE_SIZE = 100


class NodeState(enum.Enum):
    """Lifecycle state of a node as tracked by the bus."""

    CREATED = "CREATED"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


@runtime_checkable
class BusHandle(Protocol):
    """Capability interface given to nodes in on_init().

    Defined here (not bus.py) to avoid circular imports. The concrete
    _BusHandle implementation lives in bus.py and satisfies this protocol
    structurally — no explicit registration needed.
    """

    async def publish(self, topic: str, payload: Any, correlation_id: str | None = None) -> None:
        """Publish a payload to a declared topic."""
        ...

    async def request(
        self,
        topic: str,
        payload: Any,
        reply_on: str,
        *,
        timeout: float = 30.0,
    ) -> Message:
        """Publish a payload and await a correlated reply on reply_on."""
        ...

    async def topic_history(self, topic: str, n: int = 10) -> list[Message]:
        """Return the last n messages from a topic's retention buffer."""
        ...

    async def effect(
        self,
        fn: Callable[..., Any],
        args: dict[str, Any],
        *,
        kind: EffectKind = "write",
        key: str | None = None,
    ) -> Any:
        """Run ``fn(**args)`` so that handling this message again won't repeat it."""
        ...

    def state(self) -> Any:
        """The state of the agent this message is for. Changes are saved if the handler succeeds."""
        ...


class Node(ABC):
    """Abstract base class for all AgentBus nodes.

    Declare class-level attributes to describe the node's interface. Override
    the lifecycle hooks you need — all default to no-ops.

    Example:
        class PlannerNode(Node):
            name = "planner"
            subscriptions = ["/inbound/chat"]
            publications = ["/tools/request"]
            concurrency_mode = "serial"

            async def on_message(self, msg: Message) -> None:
                ...
    """

    name: ClassVar[str]
    subscriptions: ClassVar[list[str]] = []
    publications: ClassVar[list[str]] = []
    concurrency: ClassVar[int] = 1
    concurrency_mode: ClassVar[Literal["parallel", "serial"]] = "parallel"
    # Messages that may wait in memory for this node. Past that, the topic's
    # backpressure policy applies: by default they wait on disk. 0 = no limit.
    queue_size: ClassVar[int] = _DEFAULT_QUEUE_SIZE
    # Extra attempts when on_message raises. Off by default because a retry
    # repeats any side effect the failed attempt already had.
    max_retries: ClassVar[int] = 0
    # Redeliver messages this node had not finished when the process stopped.
    # Needs a durable log (SqliteLog). Delivery is at-least-once, so on_message
    # must tolerate seeing a message twice.
    durable: ClassVar[bool] = False
    # What each agent remembers between messages, if the node defines agent_id().
    # Every field needs a default. Needs a SqliteLog.
    agent_state: ClassVar[type[BaseModel] | None] = None

    @property
    def logger(self) -> logging.Logger:
        """Structured child logger for this node: ``agentbus.node.<name>``.

        Records fired inside ``on_message`` are automatically tagged with the
        current correlation ID by the bus.
        """
        return logging.getLogger(f"agentbus.node.{self.name}")

    def agent_id(self, msg: Message) -> str | None:
        """Say which agent a message is for, to make this node many agents in one.

        Messages with the same id are handled one at a time and in order. Others
        run in parallel, up to ``concurrency``. None means no agent in particular.
        """
        return None

    async def on_init(self, bus: BusHandle) -> None:
        """Called once before the node begins receiving messages."""

    async def on_message(self, msg: Message) -> None:
        """Called for each message delivered to this node."""

    async def on_shutdown(self) -> None:
        """Called when the bus begins shutdown."""


class NodeHandle:
    """Runtime wrapper around a Node instance, managed by the bus.

    Holds the message delivery queue, the concurrency semaphore, and per-node
    metrics. The bus creates one NodeHandle per registered node. Tests can
    construct NodeHandles directly without a MessageBus instance.

    Serial mode always uses Semaphore(1) regardless of node.concurrency.
    """

    def __init__(
        self,
        node: Node,
        *,
        queue_size: int = _DEFAULT_QUEUE_SIZE,
        max_errors: int = _DEFAULT_MAX_ERRORS,
    ) -> None:
        self.node = node
        self.state = NodeState.CREATED
        self.queue = NodeQueue(maxsize=queue_size)
        self.max_in_flight = 1 if node.concurrency_mode == "serial" else max(1, node.concurrency)
        self.semaphore = asyncio.Semaphore(self.max_in_flight)
        # Log offsets taken but not finished, and the highest one taken so far.
        self._in_flight: set[int] = set()
        self._oldest: list[int] = []  # heap; may hold finished offsets below the top
        self._last_offset: int = 0
        self.saved_cursor: int | None = None
        # Held messages queued to run again. They are older than the cursor.
        self.resumed: set[int] = set()
        self.has_agents = type(node).agent_id is not Node.agent_id
        self.agents = AgentQueues(queue_size)
        # Per-node metrics (updated by the bus during spin)
        self.messages_received: int = 0
        self.messages_published: int = 0
        self.errors: int = 0
        self.error_breaker = CircuitBreaker(name=f"node:{node.name}", max_failures=max_errors)

    def take(self, offset: int) -> None:
        """A message left the queue. Queues deliver in offset order."""
        if offset not in self._in_flight:
            self._in_flight.add(offset)
            heapq.heappush(self._oldest, offset)
            self._last_offset = max(self._last_offset, offset)

    def finish(self, offset: int) -> int:
        """Returns the offset up to which everything is finished."""
        self._in_flight.discard(offset)
        while self._oldest and self._oldest[0] not in self._in_flight:
            heapq.heappop(self._oldest)
        return self._oldest[0] - 1 if self._oldest else self._last_offset
