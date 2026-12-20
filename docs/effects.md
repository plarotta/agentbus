# Actions that don't repeat

An agent that charges a card and then crashes has a problem: did the charge go
through? Running the step again may charge twice. Skipping it may lose the
payment. `bus.effect()` runs an action on the outside world and remembers it, so
handling the same message again never silently repeats it.

```python
from agentbus import MessageBus, Node, SqliteLog

class Billing(Node):
    name = "billing"
    subscriptions = ["/orders"]
    durable = True

    async def on_init(self, bus):
        self.bus = bus

    async def on_message(self, msg):
        receipt = await self.bus.effect(charge, {"amount": msg.payload.amount})
        await self.bus.effect(send_receipt, {"to": msg.payload.email}, kind="idempotent")

bus = MessageBus(log_store=SqliteLog("journal.db"))
```

The ledger is stored in the `SqliteLog`, so `effect()` needs one. Set
`durable = True` to have a restarted process pick up unfinished messages.

## Choose a kind

| Kind | Use it for | If it never reported back |
|------|------------|---------------------------|
| `"write"` (default) | Anything that must not happen twice | Held until someone says whether it happened |
| `"idempotent"` | Services that accept an idempotency key, as most payment services do | Runs again with the same key |
| `"read"` | Lookups and model calls | Runs again |

An `"idempotent"` function receives the key as an `idempotency_key` argument. Pass
it on to the service. Prefer this kind where you can, because nobody has to be
asked.

A finished action of any kind returns its recorded result instead of running
again.

**Put model calls through `effect()` too**, as a `"read"`. A model may decide
differently the second time, and recording its reply keeps the second attempt on
the same path.

## When the outcome is unknown

If a `"write"` raises, or the process stops before it returns, nobody can know
whether it happened. AgentBus then:

1. raises `InDoubt` in the handler, if the action is asked for again;
2. holds the message and carries on with the next one (for
   [agents by ID](agents.md), with the next one for another agent);
3. publishes a `held` event to `/system/lifecycle` and logs a warning.

Check what really happened, then settle it:

```python
for action in bus.in_doubt():
    print(action.key, action.tool, action.args, action.error)

bus.mark_done(key, result)   # it happened; result is what the function would have returned
bus.mark_not_done(key)       # it didn't; run it again
```

The message is then handled again. Held messages survive a restart.

If your function knows that nothing happened, such as when a card is declined,
raise `EffectNotDone`. The action isn't held, and a retry may run it again.

The same goes for a node that **changes its mind**. If it charged 10 before the
crash and asks to charge 12 afterwards, the message is held with both versions
shown (`action.state == "conflict"`). `mark_done()` keeps the first charge,
`mark_not_done()` allows the new one.

## How an action is recognised

By the node, the message being handled, the function's name and its arguments. Two
identical calls in one handler count as two actions. Messages a handler publishes
get the same ids when it runs again, so nodes further along recognise them.

Pass `key="order-17"` to choose the identity yourself. The action then happens once
for that key, whichever message or node asks.

## Good to know

- Arguments and results are stored as JSON. With a return annotation, such as
  `-> Receipt`, you get that type back. Without one, you get plain JSON data.
- A write waits for the disk before it starts, so a power cut can't hide it.
- Renaming a node or a function makes its earlier actions unrecognisable. Settle
  anything in doubt first.
- Actions called directly, without `effect()`, are not protected. `agentbus chat`
  and its built-in tools don't use the ledger yet.
- One process at a time may use a journal.
- `SqliteLog.prune()` also forgets finished actions of the messages it removes. It
  keeps held messages and actions with a key of their own.

## How this is tested

[`tests/crash`](https://github.com/plarotta/agentbus/tree/main/tests/crash) kills a
payment job at every point where it saves or acts, restarts it, and checks the
charges, the receipts and what each agent remembers. It drives the program from outside, so it can test an
implementation in any language.
