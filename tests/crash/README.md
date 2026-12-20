# Crash test

`check.py` kills a program at every point where it saves something or acts on the
outside world, restarts it, and counts what really happened. It only talks to the
program through the command line and files, so any implementation of AgentBus, in
any language, can be held to the same result.

```bash
python tests/crash/check.py                      # the Python implementation
python tests/crash/check.py -- ./my-program      # another one
python tests/crash/check.py --twice              # crash again during recovery (very slow)
python tests/crash/check.py --twice --sample 500 # 500 of those, chosen at random
```

## The job

Three orders arrive: `ann 1`, `ben 1` and `ann 2`. One node passes them on. A
second node has one agent per customer. For each order, the agent charges the
customer (a `write`), sends a receipt (an `idempotent` action), and adds the order
to its memory.

Whatever happens in between:

- each order is charged once, has one receipt and is remembered once;
- `ann 1` comes before `ann 2`, everywhere;
- if it is unknown whether one customer was charged, the other is still served.

## What a program must do

| Command | Behaviour |
|---------|-----------|
| `<program> run <dir>` | Publish the orders if `<dir>/ordered` doesn't exist yet, then create it. Do all work that can be done, then exit with 0. Print `steps <n>`. |
| `<program> doubts <dir>` | Print a line for each action whose outcome is unknown: its key, then the order, such as `ann 1`. |
| `<program> settle <dir> <key> done\|not-done` | Record the answer. The next `run` acts on it. |
| `<program> memory <dir> <customer>` | Print the numbers of the orders the agent remembers, in order. |

- Keep all state in `<dir>`.
- Append a line to `<dir>/world` for each thing that really happens:
  `charge ann 1`, or `receipt ann 1 <idempotency key>`.
- Count a step before and after each save and each line written to `world`. With
  `CRASH_AT=<n>` in the environment, exit with code 9 on reaching step `n`.

A receipt sent twice with the same key counts once, because the receiver can
recognise it. Start counting after the orders are published, because nothing has
been accepted before that.
