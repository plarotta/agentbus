# Agents by ID

Define an agent once and run any number of copies. Give the node an `agent_id()`,
and each ID becomes an agent with its own memory and its own message order.

```python
from pydantic import BaseModel
from agentbus import MessageBus, Node, SqliteLog

class Memory(BaseModel):
    turns: list[str] = []

class Support(Node):
    name = "support"
    subscriptions = ["/tickets"]
    publications = ["/replies"]
    durable = True
    concurrency = 10_000        # agents working at the same moment
    agent_state = Memory        # what each agent remembers

    def agent_id(self, msg):
        return msg.payload.customer

    async def on_init(self, bus):
        self.bus = bus

    async def on_message(self, msg):
        memory = self.bus.state()
        memory.turns.append(msg.payload.text)
        ...

bus = MessageBus(log_store=SqliteLog("journal.db"))
```

## What you get

- **Order.** Messages for one agent are handled one at a time, in the order they
  were published. Different agents run in parallel, up to `concurrency`.
- **Memory.** `bus.state()` returns the agent's own `agent_state`. Change it
  freely: it is saved when the handler finishes, and left as it was if the handler
  fails.
- **Exactly one change per message.** The memory and the fact that the message was
  finished are saved together. A message delivered again after a crash, or
  published twice by a node that was restarted, doesn't count twice.
- **Agents that cost nothing while they wait.** Between messages an agent is a row
  in the journal. Starting a process with 100,000 saved agents takes as long as
  starting one with none.

## When an action is in doubt

If one agent has an [action with an unknown outcome](effects.md), its later
messages wait until the question is settled, so that they are still handled in
order. Other agents carry on.

## Good to know

- Every field of `agent_state` needs a default, because a new agent starts with an
  empty one. This also lets you add fields later.
- The memory is read and written for every message, so keep it to what the agent
  needs. Store large files elsewhere.
- `agent_id()` may return `None`. The message is then handled like any other, with
  no memory or order.
- Without `agent_state`, agents also work with the default in-memory log. They keep
  their order, but not across a restart.
- After 10 errors in a row a normal node is stopped. A node with agents is not,
  because that would stop all of them.
- The same ID in two nodes is two agents. Renaming a node starts all its agents
  afresh.

## Agents by ID or separate nodes?

Use separate nodes for agents that do **different** jobs, such as a planner and a
reviewer. Use IDs for many agents doing the **same** job, such as one per customer.
Separate nodes are kept in memory and each has its own tasks, at roughly 15 KB
each.
