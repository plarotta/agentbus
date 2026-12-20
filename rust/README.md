# The Rust core

The first slice of the core that AgentBus is moving to. It isn't connected to the
Python package yet. What it can do already:

- **Undo.** Take back one message and everything it caused, across any number of
  agents, while all others keep working (`core/src/swarm.rs`).
- **Trace.** From one bad message that was noticed, find the one that began it.
- **Rules on live replies.** Stop a reply in the middle of a sentence. Nothing of the
  forbidden text gets out, and harmless text waits only as long as it has to
  (`core/src/guard.rs`).
- **Read replies** as Anthropic and OpenAI stream them, however the bytes are cut up
  (`core/src/reply_stream.rs`).

The core does no I/O, looks at no clock and picks no random numbers. Its host does.
That's why the same code runs on a server and in a web page, and why a million random
swarms can be tested in a minute.

## See it work

**[Undo an outbreak](../demos/outbreak/)**: 100,000 pretend agents on the real core, in a
web page. Open it with `python3 -m http.server` from `demos/outbreak`. To change the Rust
side, edit `outbreak/` and run `demos/outbreak/build.sh`.

**The kill switch** cuts off a real reply from Claude:

```bash
export ANTHROPIC_API_KEY=...
cargo run --release -p kill-switch -- "Tell me about the sea." "(?i)\bwhales?\b"
```

**A live outbreak**, in which every agent is a call to Claude:

```bash
cargo run --release -p live-outbreak
```

50 assistants get mail. Two pieces of news spread among them, one real and one false: an
office supposedly closes at noon on Fridays. Assistants who believe it move their
deliveries and tell others. Then the same moment is fixed in three ways: not at all, with
a correction to everyone, and with an undo. Everyone is asked what they believe, before
any news and after each fix. It stops at $1 at the latest; change that with `--limit`. If your account runs
out of credit, it waits until you have added some. `--agents`, `--seed`
and `--parallel` change the rest.

## How an undo works

Handling one message is a *turn*. It changes the agent's state and sends messages, both
when it finishes or not at all. The swarm keeps every turn with the state from before it.

To undo a message, the agent that read it goes back to the state from before that turn.
Whatever it sent since is undone the same way, and so on. Replies that are still being
written are cancelled, and actions whose time hasn't come yet are dropped. Harmless
messages that those agents had read in the meantime go back to their inboxes, in order.

This is how Time Warp keeps parallel simulations correct
([Jefferson, 1985](https://doi.org/10.1145/3916.3988)).

**What it can't do:**

- Take back an action that was carried out. It lists those instead. Give risky actions a
  time that leaves room to notice a mistake.
- Notice a mistake. That takes a rule, a model or a person.
- Undo something from before `forget_before`. History takes memory: about 90 bytes for a
  message and the turn that handled it, plus what they say and remember.
- Avoid all repeated work. Agents that are set back handle their harmless messages again.

## Speed

One core of a small cloud machine, December 20, 2026. `core/examples/speed.rs` and
[`benchmarks/undo/speed.py`](../benchmarks/undo/speed.py) do the same work:

| | Python | Rust | |
|---|---:|---:|---:|
| Read and check pieces of 100,000 live replies, 5 rules | 540,000/s | 4,000,000/s | 7x |
| Route messages between 100,000 agents and remember what caused what | 270,000/s | 6,960,000/s | 26x |
| Undo 200,000 messages that reached 65,974 agents | 83 ms | 13.5 ms | 6x |

The Python here isn't today's bus. It's what a fast rewrite could reach, with C libraries
for JSON and regular expressions. Networks and models aren't part of either number.

## Tests

```bash
cargo test --release
cargo run --release --example worlds 1000000
```

- **Undo** runs on random swarms in which everything happens that can. Then an audit does
  every turn of every agent again, and compares. It also checks that an undo takes back
  exactly what the message caused, no more and no less.
- **Rules** run against a slow and simple version on 200,000 random texts that are cut up at
  random. What gets out must match to the byte.
- **Reply reading** cuts a sample reply in each format at every possible byte.
- **The live outbreak** runs against a pretend Claude that sometimes fails like the real one
  does: rate limits, overload and broken connections.

## Related work

- [From Spark to Fire](https://arxiv.org/abs/2603.04474) sends a false message back to be
  rewritten before others read it.
- [AgentGuard](https://arxiv.org/abs/2612.17184) cuts off an infected conversation and
  freezes the agent that received it.
- [Epistemic State Replication](https://arxiv.org/abs/2607.09748) removes a false premise,
  and what was derived from it, from one agent's memory.
- [Sherlock](https://arxiv.org/abs/2511.00330) starts the next steps of a workflow before a
  check is done, and rolls them back if it fails.

We found none that takes back a message and everything it caused across many agents while
the others keep working. If you know one, please open an issue.

## Next

1. A Python binding, so that agents by ID get undo and rules.
2. The journal, so that undo survives a restart.
3. Several machines.
