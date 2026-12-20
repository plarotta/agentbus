# Changelog

All notable changes to AgentBus are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and AgentBus adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **The first slice of a Rust core**, in `rust/`. It can undo a message together with
  everything it caused, across any number of agents, and stop a live reply in the
  middle of a sentence. Not connected to the Python package yet. See
  `rust/README.md`.
- **`demos/outbreak`**, a web page with 100,000 pretend agents on that core. Give one a
  false message, watch it spread, then take it all back.
- **`rust/live-outbreak`**, an outbreak of false news among real agents that compares
  three ways to fix it: no fix, a correction and an undo.
- **Agents by ID.** A node with an `agent_id()` is many agents in one. Each has its
  own message order and, with `agent_state`, its own memory, which changes exactly
  once per message even across a crash. Waiting agents take no memory. See
  `docs/agents.md`.
- **Effect ledger.** `await bus.effect(charge, {"amount": 10})` runs an action and
  records it, so a retry or a restart never silently repeats it. An action with an
  unknown outcome is held until `bus.mark_done()` or `bus.mark_not_done()` settles
  it, or retried with the same idempotency key. Needs a `SqliteLog`. See
  `docs/effects.md`.
- **`tests/crash`** kills a payment job at every step and counts what happened. It
  can test any implementation, in any language.
- **Durable nodes.** `Node.durable = True` with a `SqliteLog` redelivers, after a
  restart, every message the node had not finished. Delivery is at-least-once.
- **`Node.max_retries`** retries a failed `on_message`. Off by default.
- **`Node.queue_size`** sets how many messages wait in memory for a node; `0`
  means no limit.
- **`Message.trace_id`** is shared by everything one root message caused,
  including across nested requests. `/trace` follows it. Existing journals gain
  the column when opened.

### Changed
- **Registering and starting nodes no longer slows down with the square of their
  number.** 4,000 separately named nodes took 22 s; 100,000 now take about 15 s.
- A request that was answered before a crash returns that answer when the handler
  runs again, instead of asking again.
- Messages published while handling a message get ids derived from it, so a second
  attempt publishes the same ids.
- **A node that falls behind no longer loses messages.** Past `queue_size` they
  wait, compressed, in a temporary file and arrive in order. This is the new
  default topic policy, `"spill"`; `"drop-oldest"` was the old one and remains
  available. The bus warns when a backlog starts and at every tenfold increase.
  `BackpressureEvent.dropped_message_id` is `None` for those events.
- **Publishes from WebSocket clients carry `source_node="remote:<name>"`**, so an
  unauthenticated client can't pose as an in-process node. Code that matches on a
  remote client's name needs the prefix.
- **`Harness` no longer sends a temperature unless you set one.** It used to send
  `0.0`, which current Claude models reject.
- **`SqliteLog` no longer waits for the disk on every publish** (SQLite
  write-ahead logging, synced at checkpoints). A process crash still loses
  nothing; a power cut can lose the last few messages. The journal now has `-wal`
  and `-shm` files beside it while it is open.
- **Draining waits for work that running handlers still publish.** Idle nodes
  used to stop listening after 50 ms, so it was lost.
- Anthropic's default `max_tokens` is 8192 (was 1024), because thinking counts
  towards it.
- Oversized tool output keeps its start and end, up to `MAX_TOOL_OUTPUT_TOKENS`.
  `TRUNCATED_TOOL_OUTPUT_TOKENS` is removed.

### Fixed
- **Idle nodes use no processor time.** Each one checked for work 20 times a
  second, for every unit of `concurrency`.
- **Cancelling `spin()` stops the nodes.** They kept running, for example after
  each Apply in the dashboard.
- **`"drop-oldest"` only evicts the topic's own messages.** It could discard a
  message from another topic that shared the node's queue.
- **`Node.concurrency` now takes effect.** Nodes handled one message at a time
  whatever it was set to.
- **OpenAI:** chat crashed on startup, and streamed tool arguments arrived empty.
- **Anthropic:** thinking blocks are returned unmodified during a tool loop.
- **Ollama:** configuring any tool raised `AttributeError`; tools, arguments and
  results now use Ollama's documented format.
- **A tool call denied by an extension** now gets a result, so the conversation
  stays valid for the provider.
- **Install instructions** point to GitHub; the package is not on PyPI yet.

## [0.3.0] - 2026-08-15

### Added
- **Graph-engineering release surface.** The package and documentation now lead
  with AgentBus's core discipline: explicit typed edges, inspectable topology,
  and replayable graph execution. A new graph-engineering guide explains the
  design workflow and positions the bundled chat application as a complete
  reference graph.
- **PEP 561 type marker.** Published distributions now declare their inline
  type information with `agentbus/py.typed`.
- **Trusted-publishing release workflow.** Publishing a GitHub release builds,
  verifies, and uploads the source distribution and wheel through PyPI's
  OpenID Connect trusted publisher flow.

### Changed
- **Distribution name: `agentbus-graph`.** The PyPI distribution is now named
  `agentbus-graph` to avoid a collision with an existing project. The product
  name, `agentbus` import package, CLI command, configuration, and repository
  remain unchanged.

### Fixed
- **Chat memory session identity.** Chat sessions are now established before
  memory is opened, so persisted turns always use the real new or resumed
  session ID instead of the `unknown` placeholder.
- **Wheel and sdist construction with the dashboard source checked out.**
  Frontend `node_modules` is excluded from package builds while the committed
  static dashboard bundle remains available at runtime.

### Added
- **Sandboxed `bash` and `code_exec` tools.** New `agentbus.chat._sandbox`
  module ships two backends:
  - `SubprocessSandbox` (default) — runs each command in a child process
    with `RLIMIT_CPU` / `RLIMIT_AS` applied via `preexec_fn`, a scrubbed
    environment (allowlist: `PATH`, `HOME`, `LANG`, `LC_ALL`, `TERM`),
    and a per-invocation tempdir as `cwd`. On timeout, the entire process
    group is killed via `os.killpg`. Output is truncated at
    `max_output_bytes` (default 256 KiB) so a runaway process can't blow
    the LLM's context window.
  - `DockerSandbox` (opt-in) — shells out to `docker run --rm --read-only
    --memory --cpus --network=none` (unless `network: true`) with a
    single writable `/workspace` bind mount. No dependency on `docker-py`.
  Sandbox is **on by default** — an `agentbus.yaml` without a `sandbox:`
  block still gets conservative limits. The `sandbox:` block supports
  `backend`, `cpu_seconds`, `memory_mb`, `max_output_bytes`, `workdir`,
  `env_passthrough`, `image`, and `network`. Permission policy is
  evaluated *above* the sandbox, so a denied command short-circuits
  before the child process is even spawned. 20 new tests in
  `tests/test_sandbox.py`.

## [0.2.0] - 2026-04-18

### Added (Tier 1 — finishing touches)
- **`agentbus setup` wizard.** New `agentbus.setup` package adds a
  polished, linear first-run + reconfigure flow backed by `questionary`
  (`uv sync --extra tui`). The wizard prints the shared block-art
  AgentBus banner, detects existing `agentbus.yaml` (offering edit /
  overwrite / cancel), walks provider + model, built-in tools, memory,
  and each channel plugin's sub-flow, then writes the config atomically
  (tempfile + `fsync` + `os.replace`) with a `.bak` rollback pointer
  and finishes with a themed `agentbus doctor` probe. Exit codes: `0`
  wrote, `1` cancelled, `2` validation error or missing `questionary`.
  Flags: `--config PATH`, `--force`, `--skip-doctor`.

  Internally, the wizard is driven by a `Prompter` Protocol with two
  implementations: `QuestionaryPrompter` for the real TTY and
  `FakePrompter(answers)` so tests can exercise every path without a
  TTY (24 tests in `tests/test_setup.py`). `ChannelPlugin` gets a new
  `interactive_setup(prompter, existing)` hook that lets each plugin
  own its sub-flow while inheriting the wizard's styling — Slack and
  Telegram both ship themed flows. The base class delegates
  `interactive_setup` to the legacy `setup_wizard` so un-ported plugins
  keep working through the new command.

### Changed
- **Unified `agentbus chat` visual language with `agentbus setup`.** The
  chat TUI now reuses `agentbus.setup.theme.render_banner` (with a
  `tagline=` kwarg added for this purpose), so both surfaces share the
  same block-art logo, cyan accent, muted `·` separators, and `✗`
  error glyph. Prompt glyph is now a cyan `❯`, the bottom toolbar leads
  with a bold cyan `AgentBus` followed by muted metadata, and status
  verbs render in yellow while work is in flight. The headless banner
  picks up the same treatment. No behavioural changes.

### Added (Tier 3 — in progress)
- **Multi-agent orchestration (swarm).** New `agentbus.swarm` module adds
  hub-and-spoke coordination: a coordinator LLM exposes a
  `dispatch_subagent` tool via `register_swarm(bus, specs, config)` that
  routes to named sub-agents on namespaced topics
  (`/swarm/<name>/inbound`, `/swarm/<name>/outbound`). Each sub-agent is
  declared as a `SubAgentSpec(name, description, system_prompt, tools,
  model)` and runs a *fresh* `Harness` + `Session` per dispatch — no
  shared state across calls, matching claude-code's Task-tool model.
  Sub-agents never talk to each other; handoffs go through the
  coordinator only. The dispatch tool's schema inlines a one-liner
  description for each sub-agent plus a JSON-schema enum over the
  available names, so ill-formed dispatches short-circuit at the
  provider layer. `SwarmCoordinatorNode` subscribes to `/tools/request`
  with the silent-drop pattern, so it composes cleanly alongside
  `ChatToolNode`, `MCPGatewayNode`, and `MemoryNode`. Validation errors
  (unknown agent, empty task) surface as `ToolResult.error` rather than
  raising. See `examples/swarm/` for a runnable coordinator →
  researcher + writer example.
- **Multi-channel gateways.** New `agentbus.channels` package ports the
  plugin-per-channel architecture from [openclaw](https://github.com/openclaw/openclaw),
  trimmed to what agentbus needs. Two gateways ship in-tree —
  `agentbus.channels.slack` (Socket Mode via `slack-bolt`; `uv sync
  --extra slack`) and `agentbus.channels.telegram` (raw httpx long-poll
  via `getUpdates`; `uv sync --extra telegram`). Each is a subpackage
  implementing the `ChannelPlugin[ConfigT]` contract from
  `agentbus.channels.base` — `name`, `ConfigModel`, `setup_wizard`, and
  `create_gateway`. Configure via `channels:` in `agentbus.yaml`:
  ```yaml
  channels:
    slack:
      enabled: true
      app_token: ${SLACK_APP_TOKEN}
      bot_token: ${SLACK_BOT_TOKEN}
      allowed_channels: ["C01234"]
      allowed_senders: ["U01234"]
    telegram:
      enabled: true
      bot_token: ${TELEGRAM_BOT_TOKEN}
      allowed_chats: [12345]
  ```
  Inbound events go through per-channel allowlists before hitting
  `/inbound`. `OutboundChat` gains a `channel: str | None` field and a
  `metadata` dict that round-trips per-channel threading context
  (Slack `thread_ts`, Telegram `chat_id`/`message_id`) — the planner
  now echoes `InboundChat.channel` and metadata into the matching
  `OutboundChat`. The base `GatewayNode` filters outbound by its
  `channel_name` class attr so multiple gateways coexist on one bus.
  Every gateway publishes `ChannelStatus` updates on a new
  `/system/channels` topic (`starting` / `connected` / `reconnecting`
  / `error` / `stopped`), and each listener loop is guarded by a
  `CircuitBreaker` with `MAX_CONSECUTIVE_GATEWAY_FAILURES = 5` — five
  consecutive failures parks the gateway in `error` state instead of
  hammering a dead token. `agentbus channels list` / `agentbus
  channels setup <name>` round out the CLI surface.
- **Memory node.** New `agentbus.memory` module adds a `MemoryNode` that
  pairs inbound/outbound chat turns, embeds the combined text with a
  pluggable `EmbeddingProvider` (default: Ollama `/api/embed` with
  `nomic-embed-text`), and persists them to a local SQLite database
  (default `~/.agentbus/memory.db`) with struct-packed float32
  embeddings. Exposes a `memory_search` tool (registered with the
  planner automatically when memory is enabled) that embeds the query
  and ranks turns by pure-Python cosine similarity — no numpy, no
  vector-store dependency. Configure via `memory:` in `agentbus.yaml`:
  ```yaml
  memory:
    enabled: true
    provider: ollama
    model: nomic-embed-text
    base_url: http://localhost:11434
    db_path: ~/.agentbus/memory.db
  ```
  Lifecycle mirrors MCP: `open_memory_runtime()` probes the embedding
  provider before the bus starts so a missing Ollama surfaces at boot,
  not mid-conversation. Embedding failures on a single turn are logged
  and dropped (the turn is simply not stored). `MemoryNode`,
  `ChatToolNode`, and `MCPGatewayNode` all subscribe to
  `/tools/request` and silent-drop tools they don't own.
- **MCP gateway.** New `agentbus.mcp` module adds `MCPServerConfig`,
  `MCPRuntime`, and `MCPGatewayNode`. Each MCP server is spawned as a
  stdio subprocess via the official `mcp` Python SDK (optional extra,
  `uv sync --extra mcp`); its advertised tools are discovered at
  startup and registered with the planner under namespaced names
  (`mcp__<server>__<tool>`) so they can't collide with builtins. The
  gateway subscribes to `/tools/request`, silently drops anything it
  doesn't own so `ChatToolNode` and `MCPGatewayNode` compose cleanly,
  and publishes results on `/tools/result` with `CallToolResult.isError`
  mapped to the bus-facing `error` field. Configure via `mcp_servers:`
  in `agentbus.yaml`:
  ```yaml
  mcp_servers:
    - name: filesystem
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
  ```
  Lifecycle ownership is split: `open_mcp_runtime()` opens subprocesses
  inside the caller's task (the chat runner), and
  `await runtime.aclose()` runs in the same task on shutdown — this is
  required because the SDK uses anyio cancel scopes that must enter and
  exit in the same task.

### Added (Tier 2 — in progress)
- **Structured logging.** New `agentbus.logging_config` module with a
  `JSONFormatter`, a text formatter, and a `setup_logging()` entry point
  controllable via `--log-level` / `--log-format` CLI flags or
  `AGENTBUS_LOG_LEVEL` / `AGENTBUS_LOG_FORMAT` / `AGENTBUS_LOG_FILE`
  environment variables. Correlation IDs flow via a
  `contextvars.ContextVar` — the bus sets the ID around every
  `on_message` dispatch, so any `self.logger.info(...)` inside a handler
  is automatically tagged. Nodes now have a `self.logger` property that
  returns the child logger `agentbus.node.<name>`.
- **Graceful shutdown.** `MessageBus.spin()` now accepts `drain_timeout`
  (seconds to let node loops finish queued messages after shutdown is
  requested before force-cancel) and `install_signal_handlers` (wire
  SIGTERM/SIGINT to trigger cooperative exit, with a second signal
  escalating to immediate cancel). `agentbus launch` opts in by default
  (`drain_timeout=5.0`, `install_signal_handlers=True`); overridable via
  `bus.shutdown.*` keys in `agentbus.yaml`. Library embedders and the
  textual TUI keep the previous behaviour (no signal handlers, immediate
  cancel) by default.
- **Atomic session persistence.** `Session.save()` now writes via a
  sibling temp file + `fsync` + `os.replace`, so a SIGKILL mid-save
  leaves either the previous full JSON or the new one at the session
  path — never a truncated file.
- **`/trace` and `/usage` slash commands.** `/trace [cid|topic] [limit]`
  walks the bus message log and prints the causal chain for a
  correlation ID (directly, by prefix match, or by looking up the most
  recent correlated message on a given topic). `/usage` aggregates
  session tokens by conversation role (user / assistant / tool_result)
  alongside the active provider + model.
- **`agentbus daemon` subcommand.** New `agentbus.daemon` module adds
  pidfile-locked foreground execution (`daemon start`), `daemon stop`
  (SIGTERM + graceful wait), `daemon status`, and `daemon install
  {systemd,launchd}` to render a service-file template for the supplied
  config. The pidfile uses an `fcntl.flock` advisory lock so a second
  instance fails fast with exit code 2 rather than racing. Templates
  hard-code `Type=simple` / foreground `ProgramArguments` so
  systemd/launchd own lifecycle — combined with the Phase 2A graceful
  shutdown path, SIGTERM from the service manager triggers a drain +
  clean exit.
- **Tool permission policy.** New `permissions:` section in
  `agentbus.yaml` lets users set a per-tool mode (`allow`, `deny`,
  `approval_required`) plus optional allowlists/denylists:
  `deny_commands` / `allow_commands` (prefix match on the leading token
  of a bash command) and `deny_paths` / `allow_paths` (directory roots,
  expanded and resolved so `../` traversal cannot escape an allowlist).
  `approval_required` prompts the user via stdin in headless TTY mode
  and fails closed otherwise, so gated tools never silently run. The
  existing default (no `permissions:` section) remains fully
  backwards-compatible.

### Added
- **Tooling.** `ruff` (lint + format), `mypy` (strict on the public API),
  `pre-commit`, and `detect-secrets` are now first-class development
  dependencies. See `docs/production-plan.md` for the full Tier 1 plan.
- **GitHub Actions CI.** Lint, typecheck, and test matrix across Python 3.12
  and 3.13.
- **`agentbus doctor`.** Diagnostic subcommand that checks Python version,
  optional-dep availability, `~/.agentbus` writability, `agentbus.yaml`
  validity, socket reachability, and provider credentials. Exits non-zero on
  any failure so it's CI-friendly.
- **`agentbus --version`.** Prints the installed version from `pyproject.toml`
  via `importlib.metadata`. Exposed as `agentbus.__version__` on the Python
  API.
- **`Topic[T]` is now properly generic.** Adding `Generic[T]` enables type
  checkers to see `Topic[InboundChat]` as a parameterized type while keeping
  the runtime `__class_getitem__` subclass-factory behavior.

### Changed
- **`MessageBus.request()`** now re-raises `RequestTimeoutError` via
  `raise ... from None`, suppressing the chained `TimeoutError` traceback that
  was surfacing in user-visible errors.
- **Provider import errors** (anthropic/openai/httpx) raise `SystemExit`
  without a chained traceback, so missing optional extras produce a clean
  one-line message.
- **`pyyaml` is now a core dependency** (previously in the `cli`/`tui` extras).
  `agentbus chat` and `agentbus launch` both require YAML parsing at startup;
  the old silent fallback to `json.loads` produced a baffling
  `JSONDecodeError` when a user installed the base package and pointed at a
  YAML config.

## [0.1.0] - 2026-04-16

Initial prototype.

### Added
- ROS-inspired typed pub/sub message bus (`MessageBus`, `Topic[T]`, `Node`).
- Wildcard topic matching (`*`, `**`) and per-topic backpressure policies
  (`drop-oldest`, `drop-newest`).
- Built-in `/system/*` topics: lifecycle, heartbeat, backpressure, telemetry.
- Unix-socket introspection server and `agentbus topic/node/graph/launch`
  subcommands.
- LLM harness (`agentbus.harness`) with provider adapters for Anthropic,
  OpenAI, and Ollama; session persistence under `~/.agentbus/sessions/`.
- Interactive `agentbus chat` mode — headless, verbose, and textual-TUI I/O
  surfaces; `ChatPlannerNode`, `ChatToolNode`, and slash commands.
- YAML launcher (`agentbus launch agentbus.yaml`) and `GatewayNode` base
  class for external-channel bridges.

[Unreleased]: https://github.com/plarotta/agentbus/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/plarotta/agentbus/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/plarotta/agentbus/releases/tag/v0.1.0
