# Crash test

`check.py` kills a program at every point where it saves something or acts on the
outside world, restarts it, and counts what really happened. It only talks to the
program through the command line and files, so any implementation of AgentBus, in
any language, can be held to the same result.

```bash
python tests/crash/check.py                      # the Python implementation
python tests/crash/check.py -- ./my-program      # another one
python tests/crash/check.py --twice              # crash again during recovery (slow)
```

## The job

An order arrives. One node passes it on, and a second node charges the customer
(a `write`), then sends a receipt (an `idempotent` action). The right outcome is one
charge and one receipt, whatever happens in between.

## What a program must do

| Command | Behaviour |
|---------|-----------|
| `<program> run <dir>` | Publish the order if `<dir>/ordered` doesn't exist yet, creating it first. Do all work that can be done, then exit with 0. Print `steps <n>`. |
| `<program> doubts <dir>` | Print the key of each action whose outcome is unknown, one per line. |
| `<program> settle <dir> <key> done\|not-done` | Record the answer. The next `run` acts on it. |

- Keep all state in `<dir>`.
- Append a line to `<dir>/world` for each thing that really happens:
  `charge`, or `receipt <idempotency key>`.
- Count a step before and after each save and each line written to `world`. With
  `CRASH_AT=<n>` in the environment, exit with code 9 on reaching step `n`.

A receipt sent twice with the same key counts once, because the receiver can
recognise it. The order itself is published in one step that the test does not
interrupt, because nothing has been accepted before that.
