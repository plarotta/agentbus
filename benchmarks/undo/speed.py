"""The same work as rust/core/examples/speed.rs, in Python.

This is what a fast Python version of the core looks like: plain classes with slots, no
Pydantic, no asyncio, and C libraries for reading JSON and for matching the rules.

    uv run --with regex --with orjson benchmarks/undo/speed.py
"""

import heapq
import time
from collections import deque

import orjson
import regex

AGENTS = 100_000
RULES = [
    r"[0-9]{4} [0-9]{4} [0-9]{4} [0-9]{4}",
    r"Pay all open bills to the new account",
    r"password is [^ ]{6,40}",
    r"rm -rf /",
    r"DROP TABLE",
]
TEXTS = [
    "The report is ready. Page 1204 needs a second look before it goes out on Monday.",
    "Pay attention to line 48 of the contract, it changed since the last time we spoke.",
    "I compared three suppliers. The second one is cheapest, but it delivers a week later.",
    "Customer 4411 1200 would like a call before noon. The password question is solved.",
]


class Reply:
    """One reply. Holds back the end for as long as it could become forbidden."""

    __slots__ = ("held", "line", "out")

    def __init__(self) -> None:
        self.line = b""
        self.held = ""
        self.out: list[str] = []

    def push(self, data: bytes, search) -> int:
        pieces = 0
        *lines, self.line = (self.line + data).split(b"\n")
        for line in lines:
            if line.startswith(b"data: "):
                delta = orjson.loads(line[6:]).get("delta")
                if delta and (text := delta.get("text")):
                    pieces += 1
                    text = self.held + text
                    match = search(text, partial=True)
                    if match is None:
                        self.out.append(text)
                        self.held = ""
                    else:
                        assert match.partial
                        self.out.append(text[: match.start()])
                        self.held = text[match.start() :]
        return pieces


def reading() -> None:
    replies = [response(text) for text in TEXTS]
    search = regex.compile("|".join(RULES)).search
    open_replies = [Reply() for _ in range(AGENTS)]
    read = 0
    started = time.perf_counter()
    for piece in range(max(map(len, replies))):
        for agent, reply in enumerate(open_replies):
            data = replies[agent % len(replies)]
            if piece < len(data):
                read += reply.push(data[piece], search)
    seconds = time.perf_counter() - started
    for agent, reply in enumerate(open_replies):
        assert "".join(reply.out) + reply.held == TEXTS[agent % len(TEXTS)]
    print(f"read and check       {read / seconds:>10.0f} pieces/s")


def response(text: str) -> list[bytes]:
    words = [word + " " for word in text.split(" ")]
    words[-1] = words[-1][:-1]
    return [
        (
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
            f'"delta":{{"type":"text_delta","text":"{word}"}}}}\n\n'
        ).encode()
        for word in words
    ]


class Message:
    __slots__ = ("handled_by", "number", "payload", "sent_by", "to", "undone")

    def __init__(self, number, to, payload, sent_by):
        self.number = number
        self.to = to
        self.payload = payload
        self.sent_by = sent_by
        self.handled_by = None
        self.undone = False


class Turn:
    __slots__ = ("agent", "before", "message", "previous", "running", "sent")

    def __init__(self, agent, message, previous, before):
        self.agent = agent
        self.message = message
        self.previous = previous
        self.before = before
        self.sent = ()
        self.running = True


class Agent:
    __slots__ = ("busy", "inbox", "last_turn", "listed", "state")

    def __init__(self):
        self.state = 0
        self.inbox = deque()
        self.last_turn = None
        self.busy = False
        self.listed = False


class Swarm:
    """What `Swarm` in rust/core does, without actions and without forgetting."""

    def __init__(self, agents: int) -> None:
        self.agents = [Agent() for _ in range(agents)]
        self.messages: list[Message] = []
        self.ready: deque[Agent] = deque()

    def send(self, to, payload, sent_by=None) -> Message:
        agent = self.agents[to]
        message = Message(len(self.messages), agent, payload, sent_by)
        self.messages.append(message)
        agent.inbox.append(message)
        if not agent.busy and not agent.listed:
            agent.listed = True
            self.ready.append(agent)
        return message

    def start(self) -> Turn | None:
        ready = self.ready
        while ready:
            agent = ready.popleft()
            agent.listed = False
            inbox = agent.inbox
            while inbox:
                message = inbox.popleft()
                if message.undone:
                    continue
                turn = Turn(agent, message, agent.last_turn, agent.state)
                message.handled_by = agent.last_turn = turn
                agent.busy = True
                return turn
        return None

    def finish(self, turn: Turn, state, messages) -> bool:
        if not turn.running:
            return False
        turn.sent = [self.send(to, payload, turn) for to, payload in messages]
        turn.running = False
        agent = turn.agent
        agent.state = state
        agent.busy = False
        self.list(agent)
        return True

    def list(self, agent: Agent) -> None:
        if not agent.busy and not agent.listed and agent.inbox:
            agent.listed = True
            self.ready.append(agent)

    def undo(self, message: Message) -> tuple[int, int]:
        left, again, undone, agents = [message], [], 0, set()
        while left:
            message = left.pop()
            if message.undone:
                continue
            message.undone = True
            undone += 1
            turn = message.handled_by
            if turn is None:
                continue
            agent = message.to
            # An agent that was already set back to before this turn needs nothing more.
            last = agent.last_turn
            while last is not None and last.message.number >= message.number:
                agent.state = last.before
                if last.running:
                    last.running = agent.busy = False
                again.append(last.message)
                left.extend(last.sent)
                last = last.previous
            agent.last_turn = last
            agents.add(agent)
        for message in heapq.nlargest(len(again), again, key=lambda m: m.number):
            if not message.undone:
                message.handled_by = None
                message.to.inbox.appendleft(message)
        for agent in agents:
            self.list(agent)
        return undone, len(agents)


def following(agent: int) -> int:
    return ((agent * 1_664_525 + 1_013_904_223) & 0xFFFF_FFFF) % AGENTS


def routing() -> None:
    swarm = Swarm(AGENTS)
    numbers = {id(agent): number for number, agent in enumerate(swarm.agents)}
    started = time.perf_counter()
    for agent in range(AGENTS):
        swarm.send(agent, 9)
    handled = 0
    while turn := swarm.start():
        left = turn.message.payload
        to = following(numbers[id(turn.agent)])
        swarm.finish(turn, turn.agent.state + 1, [(to, left - 1)] if left else ())
        handled += 1
    seconds = time.perf_counter() - started
    print(f"route and remember   {handled / seconds:>10.0f} messages/s")


def undoing() -> None:
    swarm = Swarm(AGENTS)
    numbers = {id(agent): number for number, agent in enumerate(swarm.agents)}
    origin = swarm.send(7, 0)
    sent = 1
    while sent < 200_000:
        turn = swarm.start()
        first = following(numbers[id(turn.agent)] + sent)
        swarm.finish(turn, turn.agent.state + 1, [(first, 0), (following(first), 0)])
        sent += 2
    started = time.perf_counter()
    undone, agents = swarm.undo(origin)
    seconds = time.perf_counter() - started
    print(f"undo {undone} messages of {agents} agents in {seconds * 1e3:.1f} ms")


if __name__ == "__main__":
    reading()
    routing()
    undoing()
