# What a Rust core would unlock

Workloads at the scale AgentBus is aiming for, tried on today's Python bus, on a
leaner Python one and on a sketch of a Rust core. They are the targets for the
real core, and each is meant to become a demo.

Messages a second on one core of a small cloud machine, December 19, 2026:

| Case | Needed | Today | Lean Python | Rust core, Python agents | Rule inside the core |
|------|-------:|------:|------------:|-------------------------:|---------------------:|
| **streams**: 100,000 live replies, each cut off if a card number appears | 5,000,000 | 52,513 | 214,893 | 300,099 | **8,665,877** |
| **world**: 100,000 creatures telling their neighbours where they are, 30 times a second | 9,000,000 | 54,029 | 337,961 | 615,407 | **54,940,695** |
| **market**: 10,000 trading agents seeing 1,000 prices a second | 10,000,000 | 85,708 | 526,951 | 1,251,955 | **331,625,671** |
| **voice**: 20,000 phone calls, ready to be interrupted | 2,000,000 | 56,769 | 290,282 | 460,882 | **38,441,630** |
| **payments**: 30,000 a second, every step crash-safe | 30,000 | 1,812 | 18,329 | **44,977** | – |

Tried and dropped, because today's bus can do them or nearly can: replaying a
million recorded decisions in a minute, picking up 100,000 unfinished
conversations in ten seconds, and 100,000 agents each waiting for one word in
2,000 posts a second.

## What this says

1. **Most of the first 10x is design, not language.** The lean core handles most
   messages without a task, saves many at once and skips per-message models. It
   gets 4 to 10 times more out of Python.
2. **Rust under Python agents adds another 1.4 to 2.5 times.** Beyond that, calling
   the Python function is the limit.
3. **The big step is keeping messages out of Python.** Agents need a way to hand the
   core simple rules: stop this reply if it matches, wake me if a price crosses
   this line, only send me the latest. Then Python runs when there is something to
   decide. Without that, a Rust core isn't worth its cost.

## Limits of these numbers

- No network, no real models. Every message is already in memory.
- The sketch is not the core. It skips validation, hooks, wildcards, request and
  reply, and recovery.
- "Rule inside the core" is each case's work written directly in Rust, without ids,
  offsets or saving. Expect a real rule engine to be slower.
- `compare.py` also prints `bare`: the agent's function in a loop without any bus.
  The market case passes that way, so there it is the bus that is too slow, not
  Python itself.

## Run it

```bash
uv run python benchmarks/unlocks/cases.py              # today's bus

cd benchmarks/unlocks/rust && PYO3_PYTHON=../../../.venv/bin/python cargo build --release
cp target/release/libunlocks.so ../unlocks.so          # .dylib on a Mac
cd ../../.. && .venv/bin/python benchmarks/unlocks/compare.py
```

On a Mac, build with
`cargo rustc --release -- -C link-arg=-undefined -C link-arg=dynamic_lookup`.
