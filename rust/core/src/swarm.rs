//! Routes messages between agents, and takes them back.
//!
//! Each agent handles one message at a time, in the order they were sent. Handling
//! one is a *turn*. A turn changes the agent's state and sends messages, both at the
//! moment it finishes, or not at all.
//!
//! The swarm remembers what caused what. [`Swarm::undo`] uses that to take back a
//! message together with everything it caused: agents that read it are set back to
//! just before they did, and so are agents that read what those agents sent, and so
//! on. Agents that had nothing to do with it aren't touched, and don't stop. Harmless
//! messages that were read after the bad one are handled again.
//!
//! The idea is borrowed from Time Warp, a way to run simulations in parallel that
//! David Jefferson described in 1985. There, "anti-messages" cancel what was sent too
//! early. Here they cancel what should never have been sent.

use std::cmp::Reverse;
use std::collections::{BinaryHeap, VecDeque};
use std::fmt;
use std::num::NonZeroU64;

pub type AgentId = u32;

macro_rules! ids {
    ($($(#[$doc:meta])* $name:ident),*) => {$(
        $(#[$doc])*
        #[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
        pub struct $name(NonZeroU64);

        impl $name {
            pub fn get(self) -> u64 {
                self.0.get()
            }
        }

        impl From<NonZeroU64> for $name {
            fn from(number: NonZeroU64) -> Self {
                Self(number)
            }
        }
    )*};
}

ids! {
    /// Messages are numbered in the order they were sent.
    MsgId,
    /// Turns are numbered in the order they began.
    TurnId,
    ActionId
}

/// An agent handling a message.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Turn {
    pub id: TurnId,
    pub agent: AgentId,
    pub msg: MsgId,
}

/// `P` is what a message says, `S` what an agent remembers, and `A` something an agent
/// does in the outside world.
#[derive(Clone, Debug)]
pub struct Swarm<P, S, A = ()> {
    agents: Vec<Agent<S>>,
    messages: Log<Message<P>>,
    turns: Log<TurnRecord<S>>,
    actions: Log<Action<A>>,
    /// Agents that are free and have a message, unless it was undone in the meantime.
    ready: VecDeque<AgentId>,
    /// Actions that wait until a certain time.
    waiting: BinaryHeap<Reverse<(u64, ActionId)>>,
}

#[derive(Clone, Debug, Default)]
struct Agent<S> {
    state: S,
    inbox: VecDeque<MsgId>,
    /// Including one that is still running.
    last_turn: Option<TurnId>,
    busy: bool,
    /// Already in `ready`.
    listed: bool,
}

#[derive(Clone, Debug)]
struct Message<P> {
    payload: P,
    to: AgentId,
    /// None if it came from outside the swarm.
    sent_by: Option<TurnId>,
    handled_by: Option<TurnId>,
    undone: bool,
}

#[derive(Clone, Debug)]
struct TurnRecord<S> {
    agent: AgentId,
    msg: MsgId,
    /// The agent's turn before this one.
    previous: Option<TurnId>,
    /// The agent's state at the start of the turn.
    before: S,
    /// The messages it sent have consecutive numbers.
    first_sent: Option<MsgId>,
    sent: u32,
    last_action: Option<ActionId>,
    running: bool,
}

#[derive(Clone, Debug)]
struct Action<A> {
    what: A,
    turn: TurnId,
    /// The turn's action before this one.
    previous: Option<ActionId>,
    status: Status,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Status {
    Waiting,
    CarriedOut,
    Prevented,
}

/// What [`Swarm::undo`] did, and what is left for you to do.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Undone {
    /// The messages that were taken back.
    pub messages: Vec<MsgId>,
    /// The agents that were set back, to just before they read the first of them.
    pub agents: Vec<AgentId>,
    /// How many finished turns were undone.
    pub turns: usize,
    /// Turns that were still running. Cancel them, for example by closing the
    /// connection to the model. Whatever they still do is ignored.
    pub cancel: Vec<Turn>,
    /// How many harmless messages will be handled again.
    pub again: usize,
    /// Actions that were still waiting, and won't be carried out.
    pub prevented: Vec<ActionId>,
    /// Actions that had already been carried out. The swarm can't take these back.
    pub carried_out: Vec<ActionId>,
}

/// The message is from before the point given to [`Swarm::forget_before`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TooOld;

impl fmt::Display for TooOld {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("the message is too old to be undone")
    }
}

impl std::error::Error for TooOld {}

impl<P, S: Clone + Default, A> Swarm<P, S, A> {
    /// All agents begin with the same state.
    pub fn new(agents: usize) -> Self {
        Self::with_states(vec![S::default(); agents])
    }

    /// One agent for each of these states.
    pub fn with_states(states: impl IntoIterator<Item = S>) -> Self {
        let agent = |state| Agent { state, ..Agent::default() };
        Self {
            agents: states.into_iter().map(agent).collect(),
            messages: Log::default(),
            turns: Log::default(),
            actions: Log::default(),
            ready: VecDeque::new(),
            waiting: BinaryHeap::new(),
        }
    }

    /// Send a message from outside the swarm.
    pub fn send(&mut self, to: AgentId, payload: P) -> MsgId {
        self.deliver(to, payload, None)
    }

    /// Begin the next turn, if there is an agent that is free and has a message.
    pub fn start(&mut self) -> Option<Turn> {
        while let Some(agent) = self.ready.pop_front() {
            let this = &mut self.agents[agent as usize];
            this.listed = false;
            while let Some(msg) = this.inbox.pop_front() {
                let Some(message) = self.messages.get_mut(msg.0).filter(|m| !m.undone) else {
                    continue;
                };
                let id = self.turns.push(TurnRecord {
                    agent,
                    msg,
                    previous: this.last_turn,
                    before: this.state.clone(),
                    first_sent: None,
                    sent: 0,
                    last_action: None,
                    running: true,
                });
                message.handled_by = Some(TurnId(id));
                this.last_turn = Some(TurnId(id));
                this.busy = true;
                return Some(Turn { id: TurnId(id), agent, msg });
            }
        }
        None
    }

    /// The turn is finished: save the agent's new state and send its messages.
    ///
    /// Returns false, and does neither, if the turn was undone in the meantime.
    pub fn finish(
        &mut self,
        turn: TurnId,
        state: S,
        messages: impl IntoIterator<Item = (AgentId, P)>,
    ) -> bool {
        let Some(agent) = self.running(turn) else {
            return false;
        };
        let (mut first_sent, mut sent) = (None, 0);
        for (to, payload) in messages {
            let msg = self.deliver(to, payload, Some(turn));
            first_sent.get_or_insert(msg);
            sent += 1;
        }
        let record = self.turns.get_mut(turn.0).expect("a running turn is never forgotten");
        (record.first_sent, record.sent, record.running) = (first_sent, sent, false);
        let this = &mut self.agents[agent as usize];
        this.state = state;
        this.busy = false;
        self.list(agent);
        true
    }

    /// Ask for something to be done in the outside world, but not before `time`.
    ///
    /// Until then, undoing the turn prevents it. Give a time that leaves room to notice
    /// a mistake, or one that has passed if it can't wait. Returns None, and does
    /// nothing, if the turn was undone in the meantime.
    pub fn act(&mut self, turn: TurnId, what: A, time: u64) -> Option<ActionId> {
        self.running(turn)?;
        let record = self.turns.get_mut(turn.0)?;
        let previous = record.last_action;
        let id =
            ActionId(self.actions.push(Action { what, turn, previous, status: Status::Waiting }));
        record.last_action = Some(id);
        self.waiting.push(Reverse((time, id)));
        Some(id)
    }

    /// The next action whose time has come. Carry it out: from now on it counts as done.
    pub fn next_action(&mut self, now: u64) -> Option<(ActionId, &A)> {
        loop {
            let Reverse((time, id)) = *self.waiting.peek()?;
            if time > now {
                return None;
            }
            self.waiting.pop();
            let action = self.actions.get_mut(id.0).filter(|a| a.status == Status::Waiting);
            if let Some(action) = action {
                action.status = Status::CarriedOut;
                return Some((id, &self.actions.get(id.0)?.what));
            }
        }
    }

    /// Take back a message and everything it caused.
    ///
    /// Takes time in proportion to what it caused, not to the size of the swarm.
    pub fn undo(&mut self, msg: MsgId) -> Result<Undone, TooOld> {
        if self.messages.get(msg.0).is_none() {
            return Err(TooOld);
        }
        let mut undone = Undone::default();
        let mut reread = Vec::new();
        let mut left = vec![msg];
        while let Some(msg) = left.pop() {
            let message = self.messages.get_mut(msg.0).expect("effects are newer than causes");
            if std::mem::replace(&mut message.undone, true) {
                continue;
            }
            undone.messages.push(msg);
            if let Some(turn) = message.handled_by {
                self.set_back(turn, &mut left, &mut reread, &mut undone);
            }
        }

        // What these agents read after the bad message, and wasn't caused by it.
        reread.retain(|msg: &MsgId| self.messages.get(msg.0).is_some_and(|m| !m.undone));
        reread.sort_unstable_by_key(|msg| Reverse(*msg));
        undone.again = reread.len();
        for msg in reread {
            let message = self.messages.get_mut(msg.0).expect("just found");
            message.handled_by = None;
            self.agents[message.to as usize].inbox.push_front(msg);
        }
        undone.agents.sort_unstable();
        undone.agents.dedup();
        for agent in &undone.agents {
            self.list(*agent);
        }
        Ok(undone)
    }

    /// Set an agent back to the beginning of one of its turns.
    fn set_back(
        &mut self,
        turn: TurnId,
        left: &mut Vec<MsgId>,
        reread: &mut Vec<MsgId>,
        undone: &mut Undone,
    ) {
        let agent = self.turns.get(turn.0).expect("kept as long as its message").agent;
        let this = &mut self.agents[agent as usize];
        while let Some(last) = this.last_turn.filter(|last| *last >= turn) {
            let record = self.turns.get_mut(last.0).expect("newer than `turn`");
            std::mem::swap(&mut this.state, &mut record.before);
            this.last_turn = record.previous;
            if std::mem::replace(&mut record.running, false) {
                this.busy = false;
                undone.cancel.push(Turn { id: last, agent, msg: record.msg });
            } else {
                undone.turns += 1;
            }
            reread.push(record.msg);
            left.extend(numbers(record.first_sent, record.sent));

            let mut action = record.last_action;
            while let Some(id) = action {
                let Some(record) = self.actions.get_mut(id.0) else {
                    break;
                };
                if record.status == Status::CarriedOut {
                    undone.carried_out.push(id);
                } else {
                    record.status = Status::Prevented;
                    undone.prevented.push(id);
                }
                action = record.previous;
            }
            undone.agents.push(agent);
        }
    }

    /// Find where something bad began, given one bad message that was noticed.
    ///
    /// Goes from the message to its sender, to the earliest bad message that this agent
    /// had read by then, to the sender of that one, and so on. `is_bad` decides about
    /// each message, with a rule or by asking a model. Returns the path, from the
    /// message that was noticed to the one that began it. [`undo`](Self::undo) the last.
    pub fn trace(&self, msg: MsgId, mut is_bad: impl FnMut(MsgId, &P) -> bool) -> Vec<MsgId> {
        let mut path = vec![msg];
        let mut found = Some(msg);
        while let Some(msg) = found.take() {
            let mut turn = self.messages.get(msg.0).and_then(|message| message.sent_by);
            while let Some(record) = turn.and_then(|turn| self.turns.get(turn.0)) {
                if self.payload(record.msg).is_some_and(|payload| is_bad(record.msg, payload)) {
                    found = Some(record.msg);
                }
                turn = record.previous;
            }
            path.extend(found);
        }
        path
    }

    /// Free the memory of everything before this message. It can't be undone any more.
    ///
    /// Stops early at a message that hasn't been handled yet.
    pub fn forget_before(&mut self, msg: MsgId) {
        while let Some((id, message)) = self.messages.oldest()
            && id < msg.0
        {
            let finished = message
                .handled_by
                .is_some_and(|turn| self.turns.get(turn.0).is_none_or(|record| !record.running));
            if !message.undone && !finished {
                break;
            }
            self.messages.forget_oldest();
        }
        let kept = self.messages.first_id();
        while let Some((_, record)) = self.turns.oldest()
            && record.msg.0 < kept
            && !record.running
        {
            self.turns.forget_oldest();
        }
        while let Some((_, action)) = self.actions.oldest()
            && self.turns.get(action.turn.0).is_none()
            && action.status != Status::Waiting
        {
            self.actions.forget_oldest();
        }
    }

    pub fn agents(&self) -> usize {
        self.agents.len()
    }

    /// The agent's state after its last finished turn.
    pub fn state(&self, agent: AgentId) -> &S {
        &self.agents[agent as usize].state
    }

    /// What the message says. None if it was forgotten or undone.
    pub fn payload(&self, msg: MsgId) -> Option<&P> {
        self.messages.get(msg.0).filter(|message| !message.undone).map(|message| &message.payload)
    }

    /// The agent that the message is for.
    pub fn recipient(&self, msg: MsgId) -> Option<AgentId> {
        self.messages.get(msg.0).map(|message| message.to)
    }

    /// The turn that sent the message. None if it came from outside or was forgotten.
    pub fn sender(&self, msg: MsgId) -> Option<Turn> {
        self.messages.get(msg.0)?.sent_by.and_then(|turn| self.turn(turn))
    }

    /// The messages that a turn sent.
    pub fn sent(&self, turn: TurnId) -> impl Iterator<Item = MsgId> + use<P, S, A> {
        let record = self.turns.get(turn.0);
        numbers(record.and_then(|r| r.first_sent), record.map_or(0, |r| r.sent))
    }

    /// The state of the agent when the turn began.
    pub fn before(&self, turn: TurnId) -> Option<&S> {
        self.turns.get(turn.0).map(|record| &record.before)
    }

    /// The agent's turns that weren't undone or forgotten, the latest first. The first
    /// one is still running if the agent [is busy](Self::is_busy).
    pub fn history(&self, agent: AgentId) -> impl Iterator<Item = Turn> {
        let mut next = self.agents[agent as usize].last_turn;
        std::iter::from_fn(move || {
            let id = next?;
            next = self.turns.get(id.0)?.previous;
            self.turn(id)
        })
    }

    pub fn is_busy(&self, agent: AgentId) -> bool {
        self.agents[agent as usize].busy
    }

    /// False once the turn is finished or undone.
    pub fn is_running(&self, turn: TurnId) -> bool {
        self.running(turn).is_some()
    }

    /// All messages, the oldest first, except those that were forgotten or undone.
    pub fn messages(&self) -> impl Iterator<Item = (MsgId, &P)> {
        self.messages.iter().filter(|(_, m)| !m.undone).map(|(id, m)| (MsgId(id), &m.payload))
    }

    /// The messages that the agent hasn't begun to handle, in order.
    pub fn inbox(&self, agent: AgentId) -> impl Iterator<Item = MsgId> {
        let inbox = self.agents[agent as usize].inbox.iter().copied();
        inbox.filter(|msg| self.payload(*msg).is_some())
    }

    /// What was asked for, and the turn that asked for it.
    pub fn action(&self, action: ActionId) -> Option<(&A, TurnId)> {
        self.actions.get(action.0).map(|action| (&action.what, action.turn))
    }

    /// The number of the next message.
    pub fn next_message(&self) -> MsgId {
        MsgId(self.messages.next_id())
    }

    /// How many messages and turns are remembered.
    pub fn remembered(&self) -> (usize, usize) {
        (self.messages.items.len(), self.turns.items.len())
    }

    fn turn(&self, id: TurnId) -> Option<Turn> {
        self.turns.get(id.0).map(|record| Turn { id, agent: record.agent, msg: record.msg })
    }

    /// The agent whose turn this is, if it is still running.
    fn running(&self, turn: TurnId) -> Option<AgentId> {
        self.turns.get(turn.0).filter(|record| record.running).map(|record| record.agent)
    }

    fn deliver(&mut self, to: AgentId, payload: P, sent_by: Option<TurnId>) -> MsgId {
        let message = Message { payload, to, sent_by, handled_by: None, undone: false };
        let msg = MsgId(self.messages.push(message));
        self.agents[to as usize].inbox.push_back(msg);
        self.list(to);
        msg
    }

    fn list(&mut self, agent: AgentId) {
        let this = &mut self.agents[agent as usize];
        if !this.busy && !this.listed && !this.inbox.is_empty() {
            this.listed = true;
            self.ready.push_back(agent);
        }
    }
}

fn numbers(first: Option<MsgId>, count: u32) -> impl Iterator<Item = MsgId> {
    let first = first.map_or(1, MsgId::get);
    (first..first + u64::from(count)).map(|n| MsgId(NonZeroU64::new(n).expect("ids begin at 1")))
}

/// Numbered records, of which the oldest can be forgotten.
#[derive(Clone, Debug)]
struct Log<T> {
    items: VecDeque<T>,
    forgotten: u64,
}

impl<T> Default for Log<T> {
    fn default() -> Self {
        Self { items: VecDeque::new(), forgotten: 0 }
    }
}

impl<T> Log<T> {
    fn push(&mut self, item: T) -> NonZeroU64 {
        let id = self.next_id();
        self.items.push_back(item);
        id
    }

    fn next_id(&self) -> NonZeroU64 {
        self.first_id().saturating_add(self.items.len() as u64)
    }

    /// The oldest one that isn't forgotten, or the next one if all are.
    fn first_id(&self) -> NonZeroU64 {
        NonZeroU64::MIN.saturating_add(self.forgotten)
    }

    fn place(&self, id: NonZeroU64) -> Option<usize> {
        (id.get() - 1).checked_sub(self.forgotten).map(|place| place as usize)
    }

    fn get(&self, id: NonZeroU64) -> Option<&T> {
        self.items.get(self.place(id)?)
    }

    fn get_mut(&mut self, id: NonZeroU64) -> Option<&mut T> {
        let place = self.place(id)?;
        self.items.get_mut(place)
    }

    fn iter(&self) -> impl Iterator<Item = (NonZeroU64, &T)> {
        let first = self.first_id();
        (0..).zip(&self.items).map(move |(place, item)| (first.saturating_add(place), item))
    }

    fn oldest(&self) -> Option<(NonZeroU64, &T)> {
        self.items.front().map(|item| (self.first_id(), item))
    }

    fn forget_oldest(&mut self) {
        if self.items.pop_front().is_some() {
            self.forgotten += 1;
        }
    }
}
