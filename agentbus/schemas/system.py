from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field


def _utcnow() -> datetime:
    return datetime.now(UTC)


class LifecycleEvent(BaseModel):
    """Published to /system/lifecycle on node state transitions.
    Auto-published by the bus — nodes do not publish this directly.
    """

    node: str
    event: Literal["started", "stopped", "error", "held", "init_failed"]
    error: str | None = None
    timestamp: datetime = Field(default_factory=_utcnow)


class Heartbeat(BaseModel):
    """Published to /system/heartbeat on a fixed interval (default: 30s).
    Contains a snapshot of overall bus health.
    """

    uptime_s: float
    node_count: int
    topic_count: int
    total_messages: int
    messages_per_second: float  # rolling 60s window
    node_states: dict[str, str]  # {"planner": "RUNNING", ...}
    queue_depths: dict[str, int]  # {"planner": 0, "browser": 3}


class BackpressureEvent(BaseModel):
    """Published to /system/backpressure when a node falls behind.

    Under "spill" nothing is lost: the event marks the backlog reaching the
    node's queue_size, then ten times that, and so on. The other policies publish
    one event per dropped message.
    """

    topic: str
    subscriber_node: str
    queue_size: int  # messages waiting, including this one under "spill"
    dropped_message_id: str | None = None  # None under "spill"
    policy: Literal["spill", "drop-oldest", "drop-newest"]


class ChannelStatus(BaseModel):
    """Published to /system/channels by multi-channel gateways on lifecycle
    transitions and reconnect attempts. Consumed by dashboards, the CLI
    (``agentbus topic echo /system/channels``), and anything watching for
    gateway health.
    """

    channel: str
    state: Literal["starting", "connected", "reconnecting", "error", "stopped"]
    detail: str | None = None
    timestamp: datetime = Field(default_factory=_utcnow)


class TelemetryEvent(BaseModel):
    """Published to /system/telemetry by the harness for operational observability."""

    event: Literal[
        "stall_detected",  # user re-prompted without new info
        "context_pressure",  # >80% context window used
        "tool_timeout",  # tool exceeded timeout
        "model_demotion",  # fallback provider chain activated
        "compact_triggered",  # any compaction tier fired
        "breaker_tripped",  # any circuit breaker opened
    ]
    detail: str
    session_id: str
    timestamp: datetime = Field(default_factory=_utcnow)
