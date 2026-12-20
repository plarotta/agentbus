# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Working Guidelines

Behavioral guidelines to reduce common mistakes. They bias toward caution over speed; for trivial tasks, use judgment.

**1. Think before coding.** State assumptions explicitly; if uncertain, ask. If multiple interpretations exist, present them — don't pick silently. If a simpler approach exists, say so and push back when warranted. If something is unclear, stop, name what's confusing, and ask — before implementing, not after.

**2. Simplicity first.** Minimum code that solves the problem, nothing speculative. No features beyond what was asked, no abstractions for single-use code, no unrequested "flexibility"/configurability, no error handling for impossible scenarios. If you wrote 200 lines and it could be 50, rewrite it. Test: would a senior engineer call this overcomplicated?

**3. Surgical changes.** Touch only what you must; clean up only your own mess. Don't "improve" adjacent code, comments, or formatting; don't refactor what isn't broken; match existing style even if you'd do it differently. Remove imports/vars/functions *your* changes orphaned — but leave pre-existing dead code (mention it, don't delete it) unless asked. Every changed line should trace directly to the request.

**4. Goal-driven execution.** Turn tasks into verifiable goals before looping: "fix the bug" → "write a test that reproduces it, then make it pass"; "refactor X" → "ensure tests pass before and after". For multi-step work, state a brief plan with a verify check per step.

## Project Status

MVP (Phases 1–6) and `agentbus chat` interactive mode are complete. The Tier 1/2 production-readiness work in `docs/production-plan.md` is also shipped (setup wizard, sandbox, permissions, daemon, graceful shutdown, structured logging, `/trace` + `/usage`). Tier 3 integrations (MCP, memory, swarm, Slack + Telegram channels) are shipped. The **web UI** (`agentbus ui` — workflow designer + introspection + replay + LLM builder agent) is shipped; see "Web UI architecture" below and `docs/ui.md`. See `CHANGELOG.md` for the ship log.

## What AgentBus Is

A ROS-inspired typed pub/sub message bus for LLM agent orchestration. Local-first, asyncio-native, introspection-first. The core idea: agents communicate through typed topics (pub/sub), not direct function calls. The bus owns routing; the harness owns the LLM loop. Neither knows the other's internals.

AgentBus is a **general-purpose framework** — the message bus works with or without LLMs. The harness/chat surface is one implementation built on top, not the core. The framework is layered (contracts → core → bus runtime → transport → client → node), and every layer below the harness is LLM-free.

## Layered architecture (contracts → client)

The dependency arrows point one way: **Node → BusClient → Transport → (wire) → BusCore → Contracts**, and Contracts is the only thing every layer shares. Building bottom-up:

- **Layer 1 — Contracts (`contracts.py`)**: `Envelope` (the *wire* form, `payload: dict`) + `TOPIC_SCHEMAS` registry (topic name → Pydantic model) + `register_schema`/`schema_for`/`validate_payload`. `Topic[T]` is sugar that registers its schema into the global registry on construction. `Envelope.from_message`/`to_message` convert to/from the in-process `Message[T]`; `to_message` re-validates against the registry (defense in depth — a rogue remote client can't inject a bad payload).
- **Layer 2 — BusCore (`core.py`)**: the routing heart, extracted from `MessageBus`. Owns a pluggable `LogStore`, a pattern-keyed subscription table, a synchronous hook chain, and fan-out to abstract `Sink`s. `publish(msg) -> Message | None`: validate (registry) → run hooks (block via `None` / transform) → `store.append` (assigns the offset, log is truth, *before* fan-out) → deliver the stamped message to matching sinks, pruning any that raise `SinkClosed`. `Sink.deliver` is **non-blocking** (enqueue); real async I/O happens in a drainer task. `QueueSink` (bounded queue + drop policy + `on_drop`), `CallbackSink`. `replay(from_offset, topic, limit)` and `latest_offset()` delegate to the store. `bus._message_log` / `core.log` is the store's bounded in-memory `tail`.
- **Layer 3 — Bus runtime (`bus.py`)**: `MessageBus` owns a `BusCore` and delegates validation + hooks + log to it (`bus._message_log is bus._core.log`). Public `bus.add_hook(hook)` and `bus.subscribe(pattern, sink)` delegate to the core. `bus.local_target()` returns a `_LocalBusTarget` adapter so an in-process transport client reaches Topic nodes (its `publish` runs the full pipeline). **Intermediate state (deliberate):** node delivery still flows through `Topic.put` (preserves per-topic backpressure); the core's sink registry is what transports attach to. Each bus has its **own** schema registry (`bus._registry`, populated by `register_topic`) passed to its core — *not* the module-global `TOPIC_SCHEMAS` — so two live buses reusing a topic name with different schemas can't poison each other's validation.
- **Layer 3 — Bus server (`server.py`)**: `BusServer` wraps a `LocalTarget` in a WebSocket front door (the proposal's "daemon"; named `BusServer` to avoid colliding with `daemon.py`, the `agentbus launch` process-supervisor). It owns no routing — every `publish` op goes through the target's `publish`, every `subscribe` op attaches a per-connection `_ConnectionSink` whose deliveries land on an outbound queue that a per-connection writer task drains to the socket (keeping `Sink.deliver` synchronous while I/O stays async). `start()` binds an ephemeral port by default (`server.url` / `server.port`); `stop()` closes it. Optional `websockets` dep (`ws` extra), imported lazily.
- **Layer 4 — Transport (`transport.py`)**: the client-side seam. 5-method `Transport` Protocol (`connect`, `close`, `send`, `announce_subscription`, `receive`). Two impls: `InMemoryTransport` drives a `LocalTarget` (a `BusCore` *or* `bus.local_target()`) directly in-process; `WebSocketTransport` talks to a `BusServer` over a WebSocket (JSON text frames, one op per frame: `publish`/`subscribe` client→server, `message` server→client). Both hydrate `Envelope → Message` at the boundary (re-validating against the registry). The *same* `BusClient` and server-side `BusCore` validation run over either — only the bytes move differently. `websockets` is imported lazily via `_require_websockets()` so `import agentbus` works without the `ws` extra and a misconfigured WS transport fails at construction, not mid-conversation.
- **Layer 5 — BusClient (`client.py`)**: what agents touch. Wraps a `Transport`, adds typed `publish(topic, BaseModel)`, per-pattern `subscribe(pattern) -> asyncio.Queue[Envelope]`, and `request(topic, payload, reply_on, *, timeout)`. The one piece of real async plumbing is the background **receive loop**: one task drains `transport.receive()` and routes each envelope to a pending request future (matched by `correlation_id`) or to every matching subscription queue. A client is **not a node** — it declares nothing, publishes to any known topic, subscribes to any pattern. `request`'s reply arrives on `reply_on` (a registered topic with a schema), mirroring `BusHandle.request` so the same responder serves both.

**Key design decisions (when extending these layers):**
- `Message[T]` stays the in-process envelope (typed `payload`); `Envelope` is the wire form (`payload: dict`). Conversion happens at the transport boundary, not on every in-process hop — "typed at the call site, dict on the wire."
- `BusCore` and its hooks are **synchronous** (`Hook = Callable[[Message], Message | None]`) to match `MessageBus.publish` (sync). Async hooks are a deliberate later extension — going async now would ripple `await` into every `publish` caller.
- `Message` gained optional `reply_to` (request/reply rendezvous) and `offset` (log position, stamped by the store at append) fields, both default `None`.

### Durable replay & resume

The `LogStore` protocol (`core.py`) abstracts the log: `append(msg) -> stamped msg`, `read(from_offset, topic, limit)`, `latest_offset()`, `prune(before_offset)`, plus a bounded in-memory `tail` for `/trace`/introspection. Two impls:
- **`InMemoryLog`** (default) — volatile deque; offsets reset on construction; `read` is best-effort over the tail. Preserves all pre-durability behavior.
- **`SqliteLog`** (`journal.py`, no extra dep) — durable. Offset = `AUTOINCREMENT` PK (monotonic, survives restart and `prune`, never reused unless a power cut loses the newest rows: write-ahead logging with `synchronous=NORMAL`; `latest_offset` reads `sqlite_sequence` for the true high-water). Sync-from-sync-core like `memory.py`. `read` hydrates each row to a typed `Message` against the *current* registry and **skips with a warning** on schema drift. Wire it via `MessageBus(log_store=SqliteLog(path))` or `BusCore(log_store=...)`; the caller owns `close()`.

**Resume contract** ("resume after kill"): a consumer persists the `offset` of the last message it fully processed, then on reconnect calls `subscribe(pattern, from_offset=N)`. The server (or `InMemoryTransport`) does an **atomic snapshot+attach** — because the core is synchronous, it reads `latest_offset()` (cutover `L`) and attaches the live sink in one uninterruptible step (no `await` between), then replays `(from_offset .. L]` ahead of the live stream `(L ..]`. No lock, no gap, no overlap. **At-least-once**, consumer-managed cursor. Replay reflects the same chokepoint as live (post-hook → redaction-safe). The server's per-connection outbound queue is **unbounded** so a large replay backlog is never dropped (a pathologically slow client grows memory until it disconnects — accepted v1 trade-off). Live (`from_offset=None`) subscriptions over WS have an inherent registration-ack race; use `from_offset` for reliable delivery. Auto-compaction is deferred — `prune(before_offset)` is the primitive.

## Commands

```bash
uv sync --extra dev          # install with dev deps (use uv, not pip)
uv sync --extra anthropic    # install a specific provider extra
uv sync --extra tui          # install prompt_toolkit + rich + questionary (chat TUI + setup wizard)
uv sync --extra mcp          # install the MCP SDK for mcp_servers: in agentbus.yaml
uv sync --extra slack        # install slack-bolt for channels.slack gateway
uv sync --extra telegram     # install httpx for channels.telegram gateway
uv sync --extra channels     # install both channel extras at once
uv sync --extra ws           # install websockets for WebSocketTransport + BusServer
uv sync --extra ui           # install fastapi + uvicorn for the `agentbus ui` web dashboard
uv sync --extra all          # install all optional deps
uv run pytest tests/ -v      # run all tests (646 passing)
uv run pytest tests/test_chat.py -v      # single test file
uv run pytest tests/test_chat.py::TestChatSession::test_headless_echo -v  # single test
uv run ruff check .          # lint (config in pyproject.toml [tool.ruff])
uv run ruff format .         # format (line-length 100)
uv run mypy agentbus         # type-check
uv run pre-commit run --all-files   # ruff + mypy + detect-secrets hooks
uv run agentbus chat         # launch interactive chat mode (reads ./agentbus.yaml)
uv run agentbus setup        # interactive setup wizard (writes agentbus.yaml)
uv run agentbus launch agentbus.yaml     # non-chat YAML launcher
uv run agentbus ui                       # web dashboard: design workflows, introspect, replay
cd rust && cargo test --release          # Rust core (also: cargo clippy --all-targets -- -D warnings, cargo fmt)
```

`asyncio_mode = "auto"` is set in `pyproject.toml`, so async test functions do not need `@pytest.mark.asyncio`.

## Technology Stack

- **Python 3.12+**, **Pydantic v2**, **asyncio** throughout — no threading, no sync blocking
- Generic models use `TypeVar` + `Generic[T]` (not PEP 695 `class Foo[T]` syntax) for Pydantic v2 compatibility. No `from __future__ import annotations` in Pydantic model files.
- **uv** for package management
- **Unix domain sockets** for CLI introspection interface

## Package Layout (authoritative — from PRD §9)

Files marked ✓ exist. Others are planned for later phases.

```
agentbus/
├── __init__.py              # public API
├── bus.py                   # MessageBus, _BusHandle
├── topic.py                 # Topic[T], retention buffer
├── node.py                  # Node ABC, NodeHandle, BusHandle protocol
├── node_queue.py            # NodeQueue: waiting messages, overflow to disk
├── message.py               # Message[T] frozen envelope
├── introspection.py         # TopicInfo, NodeInfo, BusGraph, SpinResult (dataclasses only)
├── errors.py                # AgentBusError hierarchy
├── agents.py                # AgentQueues, AgentStore: many agents by ID in one node
├── effects.py               # EffectLedger: actions that must not silently repeat
├── utils.py                 # CircuitBreaker
├── cli.py                   # agentbus CLI — chat, topic, node, graph, launch
├── launch.py                # YAML launcher
├── gateway.py               # GatewayNode base, v2 prep
├── mcp.py                   # MCP gateway — bridges MCP stdio servers to /tools/request
├── swarm.py                 # Hub-and-spoke multi-agent orchestration (SwarmAgentNode, SwarmCoordinatorNode)
├── daemon.py                # agentbus daemon (pidfile, systemd/launchd templates)
├── logging_config.py        # setup_logging(), JSONFormatter, correlation IDs
├── doctor.py                # agentbus doctor diagnostic
├── harness/                 # LLM harness — zero imports from agentbus.bus/topic/node
│   ├── loop.py              # Harness main loop
│   ├── session.py           # Session persistence (~/.agentbus/sessions/<id>/main.json)
│   ├── compaction.py        # Context compaction
│   ├── extensions.py        # HarnessDeps, hooks
│   └── providers/           # anthropic.py, openai.py, ollama.py (+ SystemPrompt, ToolSchema)
├── chat/                    # Interactive `agentbus chat` mode (see below)
│   ├── __init__.py          # public API: run_chat, ChatSession, ChatConfig, load_config, first_run_wizard
│   ├── _config.py           # ChatConfig dataclass, load_config, first_run_wizard
│   ├── _runner.py           # ChatSession (bus wiring, headless loop, TUI dispatch)
│   ├── _planner.py          # ChatPlannerNode (wraps Harness, bridges tool calls through the bus)
│   ├── _tools.py            # ChatToolNode + TOOL_SCHEMAS/TOOL_HANDLERS (bash, file_read, file_write, code_exec)
│   ├── _commands.py         # slash-command dispatcher + CommandResult
│   └── _tui.py              # prompt_toolkit + rich interactive shell (optional — requires `prompt_toolkit`, `rich`)
├── channels/                # Multi-channel gateway plugins (Slack, Telegram)
│   ├── __init__.py          # ChannelPlugin, ChannelRuntimeError, load_channels_from_dict, register_plugin
│   ├── base.py              # ChannelPlugin[ConfigT] ABC, MAX_CONSECUTIVE_GATEWAY_FAILURES
│   ├── loader.py            # _REGISTRY, ChannelsRuntime, open_channels_runtime
│   ├── slack/               # SlackPlugin + SlackGatewayNode (slack-bolt Socket Mode)
│   └── telegram/            # TelegramPlugin + TelegramGatewayNode (httpx long-poll)
├── setup/                   # `agentbus setup` interactive wizard (questionary + ANSI theme)
│   ├── __init__.py          # run_setup, Prompter, QuestionaryPrompter, FakePrompter, PromptCancelled
│   ├── theme.py             # palette + banner + section/note renderers (ANSI only)
│   ├── prompter.py          # Protocol + Questionary impl + FakePrompter for tests
│   └── wizard.py            # linear flow: banner → config-detect → provider → tools → memory → channels → doctor
├── schemas/
│   ├── system.py            # LifecycleEvent, Heartbeat, BackpressureEvent, TelemetryEvent, ChannelStatus
│   ├── common.py            # InboundChat, OutboundChat, ToolRequest, ToolResult
│   └── harness.py           # ToolCall, ToolResult, ContentBlock, PlannerStatus, ConversationTurn
└── nodes/
    └── observer.py          # ObserverNode
```

## Key Implementation Patterns

### Message construction
Nodes never construct `Message` objects. They pass raw payloads to `BusHandle.publish()`. The bus builds the full `Message` envelope (setting `id`, `timestamp`, `source_node`, `topic`). The frozen model guarantees `source_node` integrity from creation.

### ToolResult naming
`ToolResult` exists in two places intentionally:
- `schemas/common.py` — bus-facing; published as a message on `/tools/result`
- `schemas/harness.py` — harness-internal; returned by the `tool_executor` callback

They have identical fields. The PlannerNode bridge maps between them. When importing both in the same file, alias one: `from agentbus.schemas.common import ToolResult as BusToolResult`.

### Harness isolation
`agentbus/harness/` has **zero imports** from `agentbus.bus`, `agentbus.topic`, or `agentbus.node`. The only connection is the `tool_executor: Callable` passed to `Harness(...)` at construction time. Tests for the harness layer inject fake deps via `HarnessDeps` — no bus instance needed.

### Built-in `/system` topics
Auto-registered by the bus at `__init__` — nodes never publish to these:
- `/system/lifecycle` — `LifecycleEvent` on node state transitions
- `/system/heartbeat` — `Heartbeat` snapshot every 30s
- `/system/backpressure` — `BackpressureEvent` when a node falls behind or a message is dropped
- `/system/telemetry` — `TelemetryEvent` from the harness
- `/system/channels` — `ChannelStatus` from multi-channel gateways

### Circuit breakers
Every retry loop uses a `CircuitBreaker` from `utils.py`. Named constants per operation:
- Compaction: `MAX_CONSECUTIVE_COMPACT_FAILURES = 3`
- Tool execution: `MAX_CONSECUTIVE_TOOL_FAILURES = 5`
- Provider calls: `MAX_CONSECUTIVE_PROVIDER_FAILURES = 3`
- Node errors: `MAX_CONSECUTIVE_NODE_ERRORS = 10`

### Wildcard topic matching
The bus finds topics through `TopicIndex` (`topic.py`), a tree with one level per path segment. Never loop over all topics per node: with one topic per node that is quadratic. `Topic.matches(pattern)` supports two wildcards: `*` (exactly one path segment) and `**` (zero or more segments). These work at any position in the pattern, not just the final segment. Implementation: `Topic.matches()` delegates to the module-level `_match_pattern(pattern, name)`, which calls a recursive `_match_parts` helper. `_match_pattern` is also used where a single name is checked, such as a publish or a log entry.

### Backpressure policy scope
Backpressure policy is **per-topic**, not per-subscriber. `Topic(..., backpressure_policy="spill"|"drop-oldest"|"drop-newest")`, default `"spill"`. A `"block"` policy is deliberately absent: agent graphs have cycles, so blocking publishers can deadlock.

### NodeState naming
`NodeState` uses `CREATED`/`STOPPED` (not `INIT`/`SHUTDOWN` as plan spec says). These name the state the node is *in*, not the transition it's *doing*. All four values: `CREATED` (initial), `RUNNING` (after on_init), `STOPPED` (after on_shutdown), `ERROR` (circuit breaker tripped).

### Error hierarchy
All custom exceptions inherit from `AgentBusError` (base class in `errors.py`).

### Logging
- One logger tree rooted at `agentbus`. Submodules use `logging.getLogger(__name__)`. Nodes access `self.logger` → `agentbus.node.<name>` (child of the root).
- `agentbus.logging_config.setup_logging(level=..., format="text"|"json", stream=...)` is the single entry point. Idempotent — safe to call from tests. Env overrides: `AGENTBUS_LOG_LEVEL`, `AGENTBUS_LOG_FORMAT`, `AGENTBUS_LOG_FILE`. The CLI calls it once in `app()` before dispatching.
- Correlation IDs flow via a `contextvars.ContextVar`. `MessageBus._dispatch_message` calls `set_correlation_id(msg.correlation_id)` before `on_message` and resets it in `finally`. Any `self.logger.info(...)` inside a handler is automatically tagged — no need to pass IDs through helpers. `request_id` / topic tags / etc. can be added via `logger.info("...", extra={"topic": t})` — the JSONFormatter includes any JSON-serializable extras.

### Backpressure return pattern
`topic.put(msg)` returns `list[BackpressureEvent]` rather than publishing them directly. The bus receives the list and publishes each event to `/system/backpressure`. This keeps Topic free of bus imports.

### BusHandle as Protocol
`BusHandle` is defined as a `@runtime_checkable` `typing.Protocol` in `node.py` so `Node.on_init(bus: BusHandle)` can be type-hinted without importing from `bus.py`. The concrete implementation (`_BusHandle`) lives in `bus.py` and satisfies the protocol structurally. Exposes `publish(topic, payload)`, `request(topic, payload, reply_on, *, timeout)`, and `topic_history(topic, n)`.

### Topic[T] runtime schema binding
`Topic.__class_getitem__` captures the type parameter at class creation time:
```python
class Topic:
    def __class_getitem__(cls, schema_type):
        return type(f"Topic[{schema_type.__name__}]", (cls,), {"_schema": schema_type})

    def __init__(self, name, retention=0, description=""):
        self.schema = self.__class__._schema  # set by __class_getitem__
```
`Topic[ToolRequest]("/tools/request")` → creates a subclass with `_schema = ToolRequest`, then instantiates it.

### Unified NodeHandle queue
Each `NodeHandle` holds a single `NodeQueue` (`node_queue.py`, not one per subscribed topic). It never fills up: `maxsize` caps the messages held in memory, and the rest wait, pickled and compressed, in a temporary SQLite database that is closed once the node catches up. Default `maxsize` is `_DEFAULT_QUEUE_SIZE = 100` (defined in `node.py`). When `topic.put()` fans out, it writes the message to each subscribed node's queue. `msg.topic` in the envelope handles routing in `on_message`. `Topic.add_subscriber(node_name, queue)` receives the queue reference from the NodeHandle.

### concurrency_mode
`Node.concurrency_mode: Literal["parallel", "serial"] = "parallel"`. When `"serial"`, the bus creates `Semaphore(1)` regardless of `node.concurrency`. Use `"serial"` for nodes that mutate filesystem or system state.

Each node gets one `_node_loop` task per message it may have in flight (`NodeHandle.max_in_flight`).

### Durable nodes
`Node.durable = True` needs a `CursorStore` (a `LogStore` with `load_cursor`/`save_cursor`; `SqliteLog` is the only one). `register_node` queues everything after the node's saved cursor; a first registration saves the current end of the log instead. The cursor is the offset below which the node has finished everything (`NodeHandle.take`/`finish`, a heap, because scanning all messages in flight for each one is quadratic), which is safe because queues deliver in offset order. Delivery is at-least-once.

### Effect ledger
`BusHandle.effect(fn, args, kind=, key=)` runs an action through `EffectLedger` (`effects.py`), whose tables live in the `SqliteLog` database. The rules are in the module docstring and `docs/effects.md`; `tests/crash/check.py` verifies them from outside the process and is the spec for any other implementation (the planned Rust core included), so change it deliberately.
- **Identity is positional.** `_handle_with_retries` sets a fresh `Attempt` contextvar per try. Action keys and the ids of messages published by a handler are `uuid5(node, message id, what, nth)`, so a second attempt reproduces them. Never derive them from anything random.
- **A started `write` never reruns by itself**, not even when the handler catches the exception and calls again with other arguments: `_find` returns any outstanding action of the same tool.
- **The intent row is committed with `synchronous=FULL`** before the action runs; everything else uses the journal's `NORMAL`.
- **Held messages** (`held` table) count as finished for the cursor. `_requeue_settled` queues them again once settled; their offsets sit in `NodeHandle.resumed` so that they never move the cursor.

### Agents by ID
A node that overrides `agent_id(msg)` is many agents in one (`agents.py`, `docs/agents.md`).
- **`AgentQueues`** holds busy agents only. A message for a busy agent waits in that agent's line; `leave()` hands back the next one, which goes to the *front* of the node's queue so that any loop can take it. `_dispatch_message` returns False for a message that had to wait, so it isn't counted as handled.
- **`AgentStore.finish()` is one transaction**: state, the `finished` row, the held row and the cursor. Splitting it makes a crash apply a message twice. `finished` is keyed by message id, so a message republished under the same id is skipped too.
- **A held message blocks its agent.** Later messages for it are held on the same action, so they are requeued together, in offset order.
- **Requests have reproducible correlation ids** when made while handling a message. `find_reply` returns an answer that is already in the log, because an agent that finished a request won't answer it twice.
- Errors don't trip the circuit breaker of a node with agents: one outage would stop them all.

### `on_message` signature
`Node.on_message(self, msg: Message)` takes only the message — not `(topic, msg)`. The topic is available as `msg.topic`.

### `_utcnow()` duplication
`_utcnow()` is duplicated in `message.py`, `schemas/system.py`, and `schemas/harness.py`. Known cleanup candidate to move into `utils.py`, not blocking any active phase.

### Introspection methods on MessageBus
All implemented in `bus.py`, not `introspection.py` (data classes only live there):
- `topics() -> list[TopicInfo]` — sync
- `nodes() -> list[NodeInfo]` — sync
- `graph() -> BusGraph` — sync
- `history(topic, n) -> list[Message]` — sync; empty list if topic missing or retention=0
- `wait_for(topic, predicate, timeout) -> Message` — async; raises `RequestTimeoutError` if topic missing or timeout expires
- `echo(topic, n, filter) -> AsyncIterator[Message]` — async generator; adds a temp subscriber, always removes it on exit (including cancellation); uses a 0.5s internal timeout per `get()` to stay cancellable

### Socket server
`MessageBus(socket_path="/tmp/agentbus.sock")` starts a Unix socket server during `spin()`. Pass `socket_path=None` to disable (useful in tests). Protocol: newline-delimited JSON. Commands: `topics`, `nodes`, `node_info`, `graph`, `history`, `echo`. macOS AF_UNIX paths are limited to 104 characters — tests must use short paths (e.g. `tempfile.mkdtemp(dir="/tmp")`), not pytest's `tmp_path`.

### Test isolation by phase
Phase 1–2 tests run without a `MessageBus` instance. `Topic` fan-out tests pass `asyncio.Queue()` directly to `add_subscriber()`. `NodeHandle` tests construct handles directly. Phase 3a/3b tests use a real `MessageBus` with `spin_once()` as the primary testing primitive. Socket server tests pass `socket_path=None` on most buses and only test the socket explicitly in `test_introspection.py`.

### Graceful shutdown contract
`MessageBus.spin(drain_timeout=0.0, install_signal_handlers=False)` controls lifecycle exit:
- `drain_timeout` — seconds to let node loops keep pulling queued messages after shutdown is triggered (external timeout, signal, or stop_event). Default 0.0 cancels loops immediately on shutdown — best for tests and bounded runs. Once elapsed, remaining loops are force-cancelled.
- `install_signal_handlers` — when True, SIGTERM/SIGINT trigger cooperative exit via `stop_event`. A **second** signal escalates to immediate cancel (skips the drain window). Default False because library embedders (and the chat TUI) manage their own signals. `agentbus launch` wires `install_signal_handlers=True, drain_timeout=5.0` by default; `bus.shutdown.drain_timeout` / `bus.shutdown.install_signal_handlers` in `agentbus.yaml` override.
- Draining ends when no handler is running and no queue has messages, so work that running handlers publish is delivered too. Node loops never poll: they wait on their queue until `spin()` cancels them.
- After `until` or `max_messages` (developer-controlled bounds), draining only waits for the handlers already running.
- `add_signal_handler` failures (Windows, worker threads) are swallowed — installation is a no-op on those platforms, not a crash.

### Atomic session persistence
`Session.save()` goes through `_atomic_write_text` in `harness/session.py`: write to a sibling tempfile, `fsync`, then `os.replace`. Either the old or the new full JSON is visible at the session path — never a truncated file. Temp files are cleaned up on exception. Safe under SIGKILL mid-write.

### Daemon mode
`agentbus/daemon.py` runs `launch_sync()` in the foreground after taking an `fcntl.flock` advisory lock on the pidfile (default `~/.agentbus/agentbus.pid`). Second-instance launches fail with exit code 2. `daemon stop` reads the pidfile, sends SIGTERM, and polls `is_process_alive(pid)` until the process exits — important caveat: `os.kill(pid, 0)` returns True on **zombie** children, so tests that spawn daemons in-process must reap them (via `Popen.wait`) concurrently for `stop()` to observe the exit. In real usage the service manager is PID 1, so zombies are reaped automatically. `emit_systemd_unit` / `emit_launchd_plist` render `Type=simple` / foreground `ProgramArguments` templates that bake in the absolute path returned by `shutil.which("agentbus")` (fallback: `python -m agentbus`).

### MCP gateway
`agentbus/mcp.py` wraps the official `mcp` Python SDK (optional extra — `uv sync --extra mcp`). Configured MCP servers in `agentbus.yaml` are each spawned as a stdio subprocess; the advertised tool list is discovered once at startup and registered with the planner under `mcp__<server>__<tool>` names. The gateway subscribes to `/tools/request` alongside `ChatToolNode` and silently drops anything it doesn't own — `ChatToolNode` reciprocates by silently dropping non-builtin names, so the two coexist cleanly. `CallToolResult.isError` becomes the bus `error` field; text content blocks are concatenated, image blocks become `[image]`, everything else falls back to `str()`. **Lifecycle ownership is split** by necessity: `open_mcp_runtime()` enters the `stdio_client` / `ClientSession` async context managers in the caller's task; `MCPRuntime.aclose()` must be awaited from the same task at shutdown, because the SDK's underlying anyio cancel scopes cannot cross task boundaries. The chat runner calls `open_mcp_runtime()` at the top of `_run_inner` and `await runtime.aclose()` in the surrounding `finally` — `MCPGatewayNode.on_shutdown` does **not** close the runtime. If MCP setup fails at startup, the runner logs a warning and continues without MCP tools (does not abort the session).

### Memory node
`agentbus/memory.py` ships a `MemoryNode` that consolidates chat history into a searchable local store. Enabled via `memory: { enabled: true, ... }` in `agentbus.yaml`. Architecture:
- **Storage**: SQLite at `~/.agentbus/memory.db` by default. One row per turn: `(id, session_id, ts, user_text, assistant_text, embedding BLOB)`. Embeddings are packed with `struct.pack("{n}f", ...)` for compact float32. Search loads all rows and ranks with a pure-Python `_cosine()` — no numpy. Called **synchronously** from `on_message`, not via `run_in_executor`, because sqlite connections are thread-affine and the executor thread pool violates that. Fine at conversation-turn scale; revisit only if the store grows past ~100k rows.
- **EmbeddingProvider** is a `Protocol` with `dim` and `async embed(texts)`. Default impl is `OllamaEmbeddings` (POSTs to `/api/embed`, requires the `ollama` extra for httpx). Adding a new provider means implementing the protocol and extending `build_embedding_provider()`.
- **Pairing strategy**: planner publishes `/outbound` with a *new* correlation_id (not the inbound's), so `MemoryNode` can't use correlation to match. Instead it holds `_pending_inbound: dict[channel, InboundChat]` and on each `/outbound` does `.popitem()` to pair. Single-channel chat is the only current use case. If multi-channel support lands, pairing must be reworked (track by channel key, or thread correlation_id through the planner).
- **Tool bridge**: `MemoryNode` subscribes to `/tools/request` and replies on `/tools/result`, matching the `MCPGatewayNode` / `ChatToolNode` silent-drop pattern — it only handles `memory_search`. The tool schema is exported as `MEMORY_SEARCH_SCHEMA` and registered with the planner when the runtime is active.
- **Failure modes are fail-closed**: startup embedding probe failure → warning + continue without memory (session still runs). Per-turn embedding failure → log + drop (no partial row). Search embedding failure → returns error in the tool result.
- **Lifecycle**: `open_memory_runtime()` opens the sqlite connection and probes embeddings with `"hello"` before the bus starts. `MemoryRuntime.close()` is called in the runner's `finally`. Same split-ownership model as MCP.

### Multi-channel gateways
`agentbus/channels/` ports the plugin-per-channel pattern from [openclaw](https://github.com/openclaw/openclaw) in a trimmed form. Two channel subpackages ship in-tree: `channels/slack/` (Socket Mode via `slack-bolt`) and `channels/telegram/` (raw `httpx` long-poll). Each subpackage is self-contained and optional — importing `agentbus.channels` does **not** import the SDKs.
- **Plugin contract**: `ChannelPlugin[ConfigT]` (`channels/base.py`) exposes `name: ClassVar[str]`, `ConfigModel: ClassVar[type[BaseModel]]`, `setup_wizard(existing) -> BaseModel`, `create_gateway(config) -> GatewayNode`, and an optional `async probe(config) -> ProbeResult` for `agentbus doctor`. Uses PEP 695 generic syntax — ChannelPlugin is not a Pydantic model, so it sidesteps the Pydantic-v2 `Generic[T]` requirement that message.py/topic.py have.
- **Registry is module-global**. Each plugin subpackage calls `register_plugin(cls)` as an import-time side effect. `load_channels_from_dict` calls `_ensure_plugin_imported(name)` to lazy-import builtin plugin modules so a YAML referring to `slack:` works without the user having to import the subpackage first. Third-party plugins must be imported by the embedder.
- **Config shape**: `channels:` maps plugin name → block; each block is validated against the plugin's `ConfigModel` before the bus starts. `enabled: false` skips a channel; a bare `false` value does the same. Validation errors bubble as `ChannelRuntimeError` with the channel name prefixed.
- **Routing via `OutboundChat.channel`**: the planner echoes `InboundChat.channel` → `OutboundChat.channel`, and the base `GatewayNode` filters `_send_external` by `channel_name` (class attr). `None` channel is accepted by every gateway — legacy single-channel deployments and tests don't need to set it. This keeps Slack from trying to send Telegram replies (and vice versa) when both gateways run on the same bus.
- **Threading context via metadata**: per-channel IDs round-trip in `InboundChat.metadata` → `OutboundChat.metadata`. Slack stores `slack_channel`, `thread_ts`, `ts`; Telegram stores `chat_id`, `message_id`. Gateways read these in `_send_external` to reply in-thread.
- **`/system/channels` topic**: auto-registered by the bus at `__init__` (retention 50). Every gateway publishes `ChannelStatus(channel, state, detail)` on lifecycle transitions — states are `starting | connected | reconnecting | error | stopped`. `publish_channel_status()` is a no-op when `channel_name` is `None`, so legacy gateways don't need to opt in.
- **Reconnect primitives live in `channels/`**, not inside each gateway:
  - `reconnect.py::ReconnectPolicy` — exponential backoff with jitter (defaults: 2s → 30s, factor 1.8, jitter 25%). Each listener loop owns one; `next_delay()` advances, `reset()` on success.
  - Per-channel non-recoverable auth regex — `SLACK_NON_RECOVERABLE_RE` (token_revoked / invalid_auth / missing_scope / …) and `TELEGRAM_NON_RECOVERABLE_RE` (401 / Unauthorized / bot deleted). Matching errors publish `error` state and return immediately — no retry, no breaker decrement. Kept conservative on purpose so transient wording doesn't short-circuit.
  - `CircuitBreaker` with `MAX_CONSECUTIVE_GATEWAY_FAILURES = 5` is still the hard stop for everything else.
- **Outbound chunking**: `channels/chunking.py::chunk_text(text, limit)` splits long replies at `\n\n` / `\n` / ` ` boundaries, hard-chopping only when no boundary exists inside the window. `SLACK_TEXT_LIMIT = 8000`, `TELEGRAM_TEXT_LIMIT = 4096`. Telegram only sets `reply_to_message_id` on the first chunk so follow-ups don't re-quote.
- **Inbound dedup**: `channels/dedup.py::DedupCache` is a capacity-512 LRU keyed on the natural idempotence key (Slack `event["ts"]`, Telegram `update["update_id"]`). Survives Socket Mode redeliveries after reconnect and the race between offset ack and update dispatch.
- **Slack self-echo**: a second `DedupCache` on `SlackGatewayNode._own_ts` records every `ts` returned by `chat.postMessage`. Inbound `_handle_event` drops any event whose `ts` is in that cache so the bot doesn't respond to its own messages in public channels. `_extract_ts(resp)` handles both slack-bolt's `resp.data["ts"]` and plain dict responses used in tests.
- **Stall watchdog**: `channels/watchdog.py::StallWatchdog(idle_s, on_stall)` runs a background task that fires `on_stall` once if `heartbeat()` hasn't been called within `idle_s`. Telegram gateway heartbeats after every successful `_fetch_updates`; `on_stall` cancels the listener so the reconnect loop takes over. Idle threshold = `3 × long_poll_timeout_s + 30s` (30s of silence under normal load is expected). Slack Socket Mode relies on slack-bolt's built-in keepalive — wiring a watchdog around it would duplicate the SDK's own reconnect machinery.
- **Allowlists are mandatory security floor**: both gateways support `allowed_channels` (Slack channel IDs) / `allowed_chats` (Telegram int IDs) and `allowed_senders` (Slack user IDs). Empty list = allow all (appropriate for DM-only bots). Filtering happens *before* the event is published to `/inbound`, so unauthorized messages never reach the planner.
- **Slack specifics**: uses `AsyncSocketModeHandler` — no public HTTPS endpoint required. Requires both an app-level token (`xapp-…`, scope `connections:write`) and a bot token (`xoxb-…`). `message` + `app_mention` events only; subtypes (`channel_join`, deleted, edits) and bot-authored messages are filtered. `_require_slack_sdk()` raises `ChannelRuntimeError` with install instructions if slack-bolt isn't installed.
- **Telegram specifics**: uses httpx (already a transitive dep via `ollama` extra). Long-poll `getUpdates` with `offset` advancement — Telegram's protocol idempotence is driven by the client storing the offset. `long_poll_timeout_s` defaults to 25s (max 60 per Telegram docs). For tests, `TelegramGatewayNode(config, client=fake)` injects a fake httpx-shaped client.
- **CLI**: `agentbus channels list` prints every registered plugin (force-loads builtin ones); `agentbus channels setup <name>` dispatches to the plugin's `setup_wizard` and writes the resulting `model_dump()` back to `channels.<name>` in `agentbus.yaml`.
- **Doctor integration**: `agentbus doctor` runs each enabled plugin's `probe()` asynchronously. `SlackPlugin.probe` calls `auth.test` via `slack_sdk.web.async_client.AsyncWebClient`; `TelegramPlugin.probe` calls `getMe` via a one-shot `httpx.AsyncClient`. Both return `ProbeResult(status="ok|warn|fail", detail=...)`. Missing SDK → `warn` (not `fail`) so the check doesn't hard-block when the optional extra isn't installed.
- **Integration point is `launch` / `daemon`, not `chat`**. Chat mode owns its own stdin/TUI I/O; channel gateways are for long-running deployment. `launch.py::_register_channels` loads the block, swallows per-channel `ChannelRuntimeError`s (logs a warning and continues), and registers surviving gateways as nodes before `spin()`.
- **Deferred on purpose**: multi-account per channel, approvals / interactive replies / typing indicators, Discord / WhatsApp / Signal / iMessage adapters. These were part of openclaw's surface but scope-creep for v1.

### Multi-agent orchestration (swarm)
`agentbus/swarm.py` implements **hub-and-spoke** multi-agent coordination — a coordinator LLM exposes a `dispatch_subagent` tool that routes to named sub-agents on namespaced topics. Sub-agents never talk to each other; handoffs always go through the coordinator. Inspired by claude-code's Task tool.
- **Spec-driven**: `SubAgentSpec(name, description, system_prompt, tools, model)`. `name` becomes the topic-namespace component (`/swarm/<name>/inbound`, `/swarm/<name>/outbound`), so it must be URL-safe. `description` is inlined into the dispatch tool's schema so the coordinator LLM picks the right agent without additional round-trips.
- **One-shot per dispatch**: `SwarmAgentNode.on_message` builds a fresh `Session` + `Harness` every inbound message. Sub-agents are stateless across dispatches — the coordinator owns any long-running conversation. This matches claude-code's Task model: each call is a clean context. (A future "persistent sub-agent" mode would need a per-agent session map + cleanup policy.)
- **`register_swarm(bus, specs, config, *, timeout_s, provider)`**: the single public entry point. Registers the topic pair per spec, instantiates one `SwarmAgentNode` per spec, registers a single `SwarmCoordinatorNode`, and returns the `ToolSchema` the caller passes to its coordinator planner as `extra_tools=[...]`. Must be called *before* `bus.spin()`. `provider` is a test hook — production callers leave it `None`.
- **Correlation-ID preservation is the critical invariant**: `SwarmAgentNode` publishes its `OutboundChat` with `correlation_id=msg.correlation_id`. That is what unblocks the coordinator's `bus.request(...)` future on `/swarm/<name>/outbound`. Without it, dispatches hang until timeout.
- **Silent-drop pattern**: `SwarmCoordinatorNode` subscribes to `/tools/request` alongside `ChatToolNode` / `MCPGatewayNode` / `MemoryNode`; it ignores any request where `tool != "dispatch_subagent"`. Validation errors (unknown agent, empty task) surface as `ToolResult.error`, not exceptions — the coordinator LLM sees them as tool failures and can recover.
- **Provider system prompts**: `_make_swarm_provider` builds a provider per sub-agent with the spec's system prompt. Anthropic and OpenAI get it via `SystemPrompt(static_prefix=...)`. For providers without a `system_prompt` attribute (ollama), the prompt is prepended to the task text at dispatch time (gated on `self._prepend_system_prompt`).
- **Tool bridge reuses the existing plumbing**: sub-agent tool calls go through `/tools/request` → `ChatToolNode` (or MCPGateway) just like the coordinator's. The spec's `tools` list filters *what the sub-agent's LLM is told about*; the actual tool node decides what runs. So `tools=["bash"]` on a sub-agent means "the LLM sees bash but nothing else" — permission policies still apply downstream.
- **ClassVar shadowing**: `SwarmAgentNode.__init__` assigns per-instance `name`, `subscriptions`, `publications` (ClassVars on `Node`). Marked `# type: ignore[misc]` — the Node base treats them as class-level but the bus reads them via attribute access, so instance shadowing works at runtime. Same trick in `SwarmCoordinatorNode` for publications.
- **Deferred on purpose**: peer-to-peer sub-agent communication (mesh topology), persistent per-agent sessions, streaming responses (only final-message is returned), nested swarms (a sub-agent spawning its own swarm).

### Rust core
`rust/` is a separate Cargo workspace, not connected to the Python package yet (`rust/README.md`).
- **`core/` is sans-IO:** no I/O, no clock, no randomness, no `unsafe`. The host passes in bytes and times. Keep it that way: the tests (`tests/world`) and the browser build depend on it.
- **`Swarm::undo` must be exact.** `tests/world/mod.rs` audits random swarms: each agent's state must follow from its live history, every live message is in exactly one place, and an undo takes back neither more nor less than the message caused. Run `cargo run --release --example worlds 1000000` after touching `swarm.rs`.
- **A cancelled turn has no effect**, whatever its host still does: `finish` returns false and `act` returns None.
- **`Guard` rules need a maximum length**, because a match that could go on forever would hold the reply back forever. `Guard::new` refuses others.
- **`kill-switch/` and `live-outbreak/` call Claude and cost money.** Their tests run against a pretend API on this computer, so never need a key.
- **`demos/outbreak/core.js` is generated** by `demos/outbreak/build.sh` from `rust/outbreak`. Rebuild and commit it after changing either crate, or the page runs old code.

## Key Invariants

- `source_node` on a `Message` is always set by the bus, never by the node
- Publishing to a topic not in a node's `publications` raises `UndeclaredPublicationError`
- Publishing a payload that doesn't match the topic's schema raises `TopicSchemaError`
- `on_message` exceptions never crash the node — caught, retried up to `Node.max_retries` (default 0), logged, published to `/system/lifecycle`
- `trace_id` is stamped by `MessageBus.publish` from a contextvar set in `_dispatch_message`; `correlation_id` only matches replies to requests
- Publishes arriving through `BusServer` are stamped `source_node="remote:<name>"`; the name is unauthenticated
- The harness has zero imports from the bus layer — bridge is always via callback
- `spin_once()` is the primary testing primitive

## CLI

```bash
agentbus chat [--config agentbus.yaml] [--provider ...] [--model ...] \
              [--session ID] [--no-memory] [--verbose|--quiet] [--headless]
agentbus topic list
agentbus topic echo /tools/request
agentbus node list
agentbus node info planner
agentbus graph --format mermaid        # json | mermaid | dot
agentbus launch agentbus.yaml
agentbus daemon start agentbus.yaml              # pidfile-locked foreground run
agentbus daemon stop                              # SIGTERM + graceful wait
agentbus daemon status                            # running/stale/absent
agentbus daemon install systemd agentbus.yaml   > ~/.config/systemd/user/agentbus.service
agentbus daemon install launchd agentbus.yaml   > ~/Library/LaunchAgents/com.agentbus.daemon.plist
agentbus channels list                             # list registered channel plugins
agentbus channels setup slack                      # legacy per-channel wizard → writes channels.slack into agentbus.yaml
agentbus setup [--config PATH] [--force] [--skip-doctor]  # themed full-config wizard (questionary + ANSI theme)
agentbus ui [--config PATH] [--host H] [--port P] [--workflow-root DIR]  # web dashboard (requires `ui` extra)
```

`topic`/`node`/`graph` connect to a running bus via the Unix socket at `/tmp/agentbus.sock`. `chat` is self-contained — it builds its own bus in-process. `ui` is also self-contained — it builds its own bus and serves a browser dashboard over HTTP/WS (no socket).

## Setup wizard architecture

`agentbus setup` is the polished first-run + reconfigure flow. Entry: `cli.py::app` → `agentbus.setup.run_setup`. Three cooperating modules:

- **`setup/theme.py`** — palette + banner helpers. ANSI-only (no rich dep) so it works in dumb terminals and CI logs. Honors `NO_COLOR` and `AGENTBUS_FORCE_COLOR`. Renders the two-line block-art AgentBus logo, section headers, and tone-tagged notes (`ok/warn/fail/info/muted`).
- **`setup/prompter.py`** — `Prompter` Protocol + two impls. `QuestionaryPrompter` wraps `questionary` (via the `tui` extra) with an AgentBus-cyan style dict; `FakePrompter(answers)` consumes a scripted list so tests run the full flow without a TTY. Cancellation protocol: any Ctrl-C / Ctrl-D / empty script raises `PromptCancelled`, caught once in `run_setup`. This replaces the old scatter of `if answer is None` checks throughout the flow.
- **`setup/wizard.py`** — linear flow: banner → existing-config detection (edit/overwrite/cancel) → provider+model → tools multi-select → memory confirm → channels loop → atomic write → doctor probe → outro. All user-facing strings live in this file, not the prompter, so test assertions can compare on exact wording.

Integration points:
- **`ChannelPlugin.interactive_setup(prompter, existing) -> BaseModel`** is the themed equivalent of the legacy `setup_wizard(existing)`. The base class delegates to `setup_wizard` so unported plugins keep working through the new command. `SlackPlugin` and `TelegramPlugin` override with prompter-driven flows.
- **Atomic write** via `_atomic_write_yaml`: copy existing to `.bak`, write tempfile, `fsync`, `os.replace`. The backup is created *before* the new content is written so a crash mid-rename leaves either old or new visible, never a truncation.
- **Doctor integration**: the final section re-runs the individual `_check_*` functions from `agentbus.doctor` and pipes each result through `prompter.note(...)` with tone-mapped glyphs — the probe output stays visually coherent with the rest of the wizard. Tests pass `run_doctor=False` to skip probes that would touch the network.
- **Exit codes**: `0` (wrote), `1` (cancelled), `2` (channel validation error or questionary missing). Fresh configs with an empty existing-file skip the edit/overwrite/cancel prompt entirely.

## Chat mode architecture

`agentbus chat` wires up a full bus session for an interactive LLM conversation. Entry: `cli.py::_run_chat` → `chat._runner.run_chat` → `ChatSession.run`.

- **Config discovery**: `agentbus.yaml` in the CWD. If absent, `first_run_wizard` (in `chat/_config.py`) prompts and writes one. The wizard uses `input()` only — no external TUI deps required to bootstrap.
- **ChatConfig fields**: `provider` (ollama/mlx/anthropic/openai), `model`, `tools` (list of tool names), `memory` (bool). CLI flags `--provider/--model/--no-memory` override loaded config.
- **Provider validation is eager**: `_planner._make_provider` runs *before* bus setup and raises `SystemExit` with an install hint if the provider's optional package (e.g. `anthropic`, `openai`, `httpx`) is missing. Fail-fast, never mid-conversation. Do not defer this check into `on_init`.
- **Topics registered by ChatSession** (not auto-registered by the bus): `/inbound` (InboundChat, retention 50), `/outbound` (OutboundChat, retention 50), `/tools/request` (ToolRequest, retention 20), `/tools/result` (ToolResult, retention 20), `/planning/status` (PlannerStatus, retention 20).
- **Nodes**: `ChatPlannerNode` (subscribes `/inbound`, publishes `/outbound`, `/tools/request`, `/planning/status`; `concurrency_mode="serial"`), `ChatToolNode` (subscribes `/tools/request`, publishes `/tools/result`), `_ChatCaptureNode` (read-only bridge: `/outbound` and `/planning/status` → asyncio Queues the runner awaits).
- **Tool-call bridge**: the planner's `tool_executor` callback calls `bus.request("/tools/request", ..., reply_on="/tools/result", timeout=60)` — this is the ONLY path from harness → bus. `ChatToolNode.on_message` executes the handler and publishes `BusToolResult` with `correlation_id=msg.correlation_id` so the request future resolves. `HarnessToolResult` and `BusToolResult` are mapped explicitly in `tool_executor`.
- **Known-benign log filter**: `_ChatBusFilter` is installed on `agentbus.bus` logger during `ChatSession.run()` to suppress "no publishers" (for `/inbound`, which the runner publishes directly) and "no subscribers" (for `/tools/result`, which uses pending futures). Removed in `finally`.
- **I/O modes**, selected at `_run_inner`: headless stdin/stdout (always available), verbose headless (prints `↳ tool_name` lines from `/planning/status`), and the prompt_toolkit + rich TUI (only when stdout is a TTY AND both `prompt_toolkit` and `rich` are importable AND `--headless` is not set). TUI lives in `chat/_tui.py` — a non-fullscreen shell (normal scrollback preserved) with persistent input history, a bottom toolbar, inline `↳ tool_name` dim lines, and markdown-rendered responses. Test files mock it out.
- **Session persistence**: `Session` objects at `~/.agentbus/sessions/<uuid>/main.json`. Resume with `agentbus chat --session <id>`. `_cmd_session_list` reads from `DEFAULT_SESSION_ROOT` in `harness/session.py`.
- **Slash commands**: parsed by `chat/_commands.py::handle_command`. Returns a `CommandResult` with fields `output`, `quit`, `inspect_toggle` (TUI-only signal), `error`. New commands should return `CommandResult`, never print directly — the runner/TUI owns the output surface. `/trace` walks `bus._message_log` by `trace_id`; `/usage` aggregates `session.turns[].token_count` by role.
- **Tool definitions** live in `chat/_tools.py::TOOL_SCHEMAS` (LLM-facing JSON schema) and `TOOL_HANDLERS` (async handlers). Adding a tool requires an entry in both dicts plus listing its name in `ChatConfig.tools`.
- **Tool permissions** live in `chat/_permissions.py`. `PermissionPolicy.check(tool, params)` returns a `PermissionCheck(decision, reason)` where `decision` is one of `"allow" | "deny" | "approval_required"`. Deny rules short-circuit before approval prompts, so `mode: approval_required` + `deny_commands: ["rm"]` on `bash` is safe. File path rules always `expanduser().resolve()` both the target and the rule root before comparison, so `foo/../../etc/passwd` can't escape an `allow_paths` allowlist. `ChatToolNode` takes `permissions=` and `approval_callback=` kwargs; the callback signature is `(tool: str, params: dict, reason: str) -> Awaitable[bool]` and is called only when a check returns `approval_required`. Any exception from the callback fails closed (treated as denial). The stdin-based prompt in `ChatSession._make_approval_callback` only wires up in `headless` mode with `_is_terminal()` — TUI mode passes `None`, so gated tools are denied until a modal dialog is added.
- **Tool sandbox** lives in `chat/_sandbox.py`. `SandboxConfig` defaults to subprocess backend with `cpu_seconds=30`, `memory_mb=512`, `max_output_bytes=262144`. `build_sandbox(config)` picks `SubprocessSandbox` (default) or `DockerSandbox` (opt-in). Sandbox is **on by default** — a missing `sandbox:` block still gets conservative limits. Only `bash` and `code_exec` are sandboxed (tracked in `_tools.py::_SANDBOXED_TOOLS`); `file_read` / `file_write` rely on permissions alone since sandboxing file I/O would defeat its purpose. Ordering: `permissions.check()` runs *before* sandbox dispatch, so a denied command never reaches a child process. Subprocess backend specifics: `_preexec_limits` imports `resource` inside the closure (Windows-safe), applies `RLIMIT_CPU` and `RLIMIT_AS` (swallowing `ValueError/OSError` because macOS's `RLIMIT_AS` is unreliable — prefer Docker on Darwin for real memory isolation), and calls `os.setsid()` so timeout can `os.killpg(os.getpgid(proc.pid), 9)` the whole process group. Env is scrubbed to `DEFAULT_ENV_ALLOWLIST = ("PATH","HOME","LANG","LC_ALL","TERM")` plus `env_passthrough`. Workdir defaults to a per-invocation `tempfile.mkdtemp(prefix="agentbus-sandbox-")` that is `shutil.rmtree`'d in `finally`. Docker backend: `DockerSandbox.__init__` raises `RuntimeError` if `shutil.which("docker")` is `None`; argv wires `--rm --read-only --memory --cpus -v host:/workspace:rw -w /workspace` plus `--network none` unless `network: true`. Timeout cushion is `timeout + 2s` (container startup overhead).

## Web UI architecture (`agentbus/ui/`)

`agentbus ui` serves a browser dashboard to **design** workflows (visually + via an LLM helper), **introspect** a live bus, and **replay** durable history. FastAPI + uvicorn are an optional dependency (the `ui` extra), imported lazily via `_require_fastapi()` (mirrors `transport._require_websockets`), so `import agentbus` works without them and a missing install fails fast at `agentbus ui` startup. See `docs/ui.md` for the user-facing surface.

- **One process owns both the bus and the server** (daemon-style). `server.py::serve` inserts `--workflow-root` (default CWD) onto `sys.path`, builds a `BusSupervisor` + `WorkflowManager`, then `uvicorn.run`s the FastAPI app. The app's **lifespan** starts the bus (`supervisor.start()`) and stops it on shutdown.
- **`BusSupervisor` (`server.py`)** holds the live bus + its `spin()` task. `start`/`stop`/`reload`. `reload()` builds the *new* bus from config **before** tearing down the old one, so an import error in freshly generated code leaves the running bus untouched. It disables the introspection Unix socket by default (`disable_socket=True`) to avoid colliding with a separately-running daemon. **Known limit:** reload cancels the spin task, so node `on_shutdown` hooks don't run on apply (design-time tool — acceptable; the node tasks themselves are cancelled).
- **REST endpoints read the live bus, writes go to config + codegen.** Reads serialize the existing `introspection.py` dataclasses with `dataclasses.asdict` (`/api/graph`, `/api/topics`, `/api/nodes`); `/api/history` uses `Envelope.from_message(...).model_dump(mode="json")`. Writes (`/api/topics`, `/api/nodes`, `/api/config`, `/api/nodes/{cls}/hooks`) go through `WorkflowManager`; `/api/apply` calls `supervisor.reload()`.
- **`/ws/stream` is a thin adapter over `BusServer`'s replay logic.** It reuses `server._ConnectionSink` + `bus.local_target()` and the same atomic *snapshot-offset → subscribe → replay (offset ≤ cutover) → live* sequence as `BusServer._on_subscribe` (gap-free; durable with `SqliteLog`). `?pattern=&from_offset=`.
- **Codegen, not declarative nodes** (`codegen.py`). Nodes/schemas stay real Python — the UI *generates* them. `generate_schema_source`/`generate_node_source` are pure; `CodegenWorkspace` writes per-entity modules under `<root>/<package>/{schemas,nodes}/<snake>.py` (default package `agentbus_workflow`), then `validate_import`s them (reloads + `importlib.invalidate_caches`) so syntax/import errors surface eagerly. `agentbus.yaml` references them by import path, so `build_bus_from_config` loads them unchanged. **Payloads published from generated hooks must be the topic's Pydantic model, not a dict** (the registry rejects dicts) — the builder agent is instructed accordingly.
- **`WorkflowManager` (`workflow.py`)** is the single write path shared by the REST endpoints and the builder agent (so they can't drift). It owns `agentbus.yaml` (upsert topics/nodes by name) + the generated package + `<package>/_manifest.json` (structured specs, so editing a hook regenerates the file from its spec instead of parsing Python). Atomic writes via `harness/session.py::_atomic_write_text`.
- **Builder helper agent (`builder.py`)** is built on the **bus-free `Harness`** (per the harness-isolation invariant), not a bus node — running a second planner inside the user's workflow bus would pollute their topics. `WorkflowBuilder` owns one `Harness` + `Session`; its `tool_executor` dispatches `BUILDER_TOOL_SCHEMAS` (`read_workflow`, `inspect_graph`, `create_topic`, `create_node`, `set_hook`, `apply_changes`) straight against the `WorkflowManager` + `BusSupervisor`. Provider deps validated eagerly (fail-fast). Only Anthropic carries the system prompt natively; openai/ollama get it **prepended to the first turn** (`_pending_prefix`, same trick as `swarm.py`). The server constructs it lazily on first `/api/builder` call (provider/model from the config's top-level `provider:`/`model:` keys, default Anthropic + `claude-haiku-4-5-20251001`).
- **Frontend** (`ui/frontend/`) is a Vite + React + React Flow SPA built to `ui/static/` (served by FastAPI `StaticFiles`, mounted last so `/api` + `/ws` win). Five views: Graph (React Flow), Inspect (history + live tail), Replay (`from_offset` scrub), Design (forms → codegen + Apply), Builder (chat). `npm run build` in `ui/frontend/` regenerates `ui/static/` — commit the built assets so `agentbus ui` works without a Node toolchain.
