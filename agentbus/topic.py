from collections import deque
from typing import Any, Generic, Literal, TypeVar

from agentbus.contracts import register_schema
from agentbus.errors import TopicSchemaError
from agentbus.message import Message
from agentbus.node_queue import NodeQueue
from agentbus.schemas.system import BackpressureEvent

T = TypeVar("T")


class Topic(Generic[T]):
    """Typed pub/sub topic with fan-out, retention, and backpressure.

    Must be parameterized with a schema type before instantiation:

        topic = Topic[ToolRequest]("/tools/request", retention=10)

    Wildcard patterns (used with matches()):
        *   matches exactly one path segment
        **  matches zero or more path segments
    """

    _schema: type  # set per-subclass by __class_getitem__

    def __class_getitem__(cls, schema_type: type) -> type["Topic"]:
        # Runtime override: returns a concrete subclass bound to schema_type, so
        # `Topic[X]("/t")` produces an instance whose validate_payload checks X.
        # mypy's Generic[T] machinery handles the static side; this override
        # intentionally diverges at runtime.
        return type(
            f"Topic[{schema_type.__name__}]",
            (cls,),
            {"_schema": schema_type},
        )

    def __init__(
        self,
        name: str,
        *,
        retention: int = 0,
        description: str = "",
        backpressure_policy: Literal["spill", "drop-oldest", "drop-newest"] = "spill",
    ) -> None:
        if not hasattr(self.__class__, "_schema"):
            raise TypeError(
                "Topic must be parameterized with a schema type: use Topic[SchemaType](name)"
            )
        self.name = name
        self.retention = retention
        self.description = description
        self.backpressure_policy = backpressure_policy
        self.schema: type = self.__class__._schema
        # Topic[T] is sugar that freezes the cross-process contract: registering a
        # topic also binds its name → schema in the global registry, so transports
        # and remote clients can validate payloads without a Topic object.
        register_schema(name, self.schema)
        self._subscribers: dict[str, NodeQueue] = {}
        # maxlen=None → unbounded deque that we never append to when retention=0
        self._buffer: deque[Message] = deque(maxlen=retention if retention > 0 else None)

    def add_subscriber(self, node_name: str, queue: NodeQueue) -> None:
        """Register a node's queue to receive messages published to this topic."""
        self._subscribers[node_name] = queue

    def remove_subscriber(self, node_name: str) -> None:
        """Unregister a node from this topic. No-op if not subscribed."""
        self._subscribers.pop(node_name, None)

    def validate_payload(self, payload: Any) -> None:
        """Raise TopicSchemaError if payload is not an instance of the topic's schema."""
        if not isinstance(payload, self.schema):
            raise TopicSchemaError(
                f"Topic '{self.name}' expects {self.schema.__name__}, got {type(payload).__name__}"
            )

    def put(self, msg: Message) -> list[BackpressureEvent]:
        """Fan-out msg to all subscriber queues. Returns any BackpressureEvents.

        Does not validate the payload — the bus calls validate_payload() before put().
        The retention buffer is updated unconditionally before fan-out.
        """
        if self.retention > 0:
            self._buffer.append(msg)

        events: list[BackpressureEvent] = []
        for node_name, queue in self._subscribers.items():
            events.extend(self._deliver(msg, node_name, queue))
        return events

    def _deliver(self, msg: Message, node_name: str, queue: NodeQueue) -> list[BackpressureEvent]:
        limit = queue.maxsize
        waiting = queue.qsize()
        if limit <= 0 or waiting < limit:
            queue.put_nowait(msg)
            return []

        dropped: Message | None = None
        if self.backpressure_policy == "spill":
            queue.put_nowait(msg)  # past the limit, the queue stores it on disk
            # Report a growing backlog at the limit, then at every tenfold increase.
            while waiting > limit and waiting % 10 == 0:
                waiting //= 10
            if waiting != limit:
                return []
        elif self.backpressure_policy == "drop-oldest":
            # Only this topic's own messages: the queue is shared with topics
            # that may not allow drops.
            dropped = queue.drop_oldest(self.name)
            queue.put_nowait(msg)
            if dropped is None:
                return []
        else:  # drop-newest
            dropped = msg

        return [
            BackpressureEvent(
                topic=self.name,
                subscriber_node=node_name,
                queue_size=queue.qsize() if dropped is None else limit,
                dropped_message_id=None if dropped is None else dropped.id,
                policy=self.backpressure_policy,
            )
        ]

    def history(self, n: int | None = None) -> list[Message]:
        """Return messages from the retention buffer. Returns all if n is None."""
        if n is None:
            return list(self._buffer)
        return list(self._buffer)[-n:]

    def matches(self, pattern: str) -> bool:
        """Return True if this topic's name matches the subscription pattern.

        Wildcards:
            *   matches exactly one path segment
            **  matches zero or more path segments
        """
        return _match_pattern(pattern, self.name)


class TopicIndex:
    """Finds the topics a pattern matches without comparing it to each one.

    A tree with one level per path segment, so a lookup only visits branches that
    can match: one path for an exact name, more where the pattern has wildcards.
    """

    def __init__(self) -> None:
        # Segment → subtree. The topic that ends at a level is stored under None.
        self._root: dict[str | None, Any] = {}

    def add(self, topic: Topic) -> None:
        level = self._root
        for part in topic.name.split("/"):
            level = level.setdefault(part, {})
        level[None] = topic

    def match(self, pattern: str) -> list[Topic]:
        found: dict[str, Topic] = {}  # "**" can reach a topic more than one way
        self._walk(self._root, pattern.split("/"), found)
        return list(found.values())

    def _walk(
        self, level: dict[str | None, Any], parts: list[str], found: dict[str, Topic]
    ) -> None:
        if not parts:
            if None in level:
                found[level[None].name] = level[None]
            return
        if parts[0] == "**":
            self._walk(level, parts[1:], found)
        if parts[0] in ("*", "**"):
            rest = parts if parts[0] == "**" else parts[1:]
            for part, below in level.items():
                if part is not None:
                    self._walk(below, rest, found)
        elif parts[0] in level:
            self._walk(level[parts[0]], parts[1:], found)


def _match_pattern(pattern: str, name: str) -> bool:
    """Match a topic name against a wildcard subscription pattern."""
    return _match_parts(pattern.split("/"), name.split("/"))


def _match_parts(p_parts: list[str], n_parts: list[str]) -> bool:
    if not p_parts and not n_parts:
        return True
    if not p_parts:
        return False
    if p_parts[0] == "**":
        # Consume zero or more name segments.
        return any(_match_parts(p_parts[1:], n_parts[i:]) for i in range(len(n_parts) + 1))
    if not n_parts:
        return False
    if p_parts[0] == "*" or p_parts[0] == n_parts[0]:
        return _match_parts(p_parts[1:], n_parts[1:])
    return False
