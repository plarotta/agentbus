//! A small random swarm in which everything happens that can, followed by an audit
//! that checks every agent's whole history.
//!
//! The pretend agents are predictable: what one remembers and sends depends only on
//! what it remembered and read. So the audit can do each turn again, and compare.

use std::collections::{BTreeSet, HashSet};
use std::num::NonZeroU64;

use agentbus_core::{ActionId, AgentId, MsgId, Swarm, Turn, TurnId};

pub struct Random(u64);

impl Random {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        mix(self.0)
    }

    fn below(&mut self, limit: usize) -> usize {
        (self.next() % limit as u64) as usize
    }
}

fn mix(n: u64) -> u64 {
    let n = (n ^ (n >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    let n = (n ^ (n >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    n ^ (n >> 31)
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Memory {
    /// Depends on every message read so far, and on their order.
    sum: u64,
    /// Whether one of them was bad, or was caused by a bad one.
    tainted: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Note {
    number: u64,
    /// How many more times this can lead to other messages.
    hops: u8,
    tainted: bool,
}

/// What an agent does with a message.
fn handle(agents: usize, before: Memory, note: Note) -> (Memory, Vec<(AgentId, Note)>) {
    let sum = mix(before.sum ^ mix(note.number));
    let after = Memory { sum, tainted: before.tainted || note.tainted };
    let mut random = Random(sum);
    let count = if note.hops == 0 { 0 } else { random.below(4) };
    let send = |_| {
        let note = Note { number: random.next(), hops: note.hops - 1, tainted: after.tainted };
        (random.below(agents) as AgentId, note)
    };
    (after, (0..count).map(send).collect())
}

/// How often the interesting things happened.
#[derive(Clone, Copy, Debug, Default)]
pub struct Tally {
    pub turns: usize,
    pub undone_messages: usize,
    pub cancelled_turns: usize,
    pub prevented_actions: usize,
    pub late_undos: usize,
}

struct World {
    random: Random,
    swarm: Swarm<Note, Memory, TurnId>,
    running: Vec<Turn>,
    time: u64,
    asked: Vec<ActionId>,
    carried_out: HashSet<ActionId>,
    /// Those that the swarm says were carried out before their turn was undone.
    too_late: HashSet<ActionId>,
    tally: Tally,
}

/// Run a random swarm and audit it. Panics if anything is out of place.
pub fn run(seed: u64) -> Tally {
    let mut random = Random(mix(seed));
    let agents = 1 + random.below(8);
    let forgetful = random.below(4) == 0;
    let mut world = World {
        random,
        swarm: Swarm::new(agents),
        running: Vec::new(),
        time: 0,
        asked: Vec::new(),
        carried_out: HashSet::new(),
        too_late: HashSet::new(),
        tally: Tally::default(),
    };

    for _ in 0..30 + world.random.below(170) {
        world.step();
        match world.random.below(100) {
            0..5 => {
                if let Some(msg) = world.any_message() {
                    world.undo(msg);
                    world.audit();
                }
            }
            5..7 if forgetful => {
                if let Some(msg) = world.any_message() {
                    world.swarm.forget_before(msg);
                }
            }
            _ => {}
        }
    }
    world.an_outbreak();
    world.settle();
    world.tally
}

impl World {
    fn agents(&self) -> usize {
        self.swarm.agents()
    }

    fn send(&mut self, tainted: bool) -> MsgId {
        let to = self.random.below(self.agents()) as AgentId;
        self.swarm.send(to, Note { number: self.random.next(), hops: 3, tainted })
    }

    fn step(&mut self) {
        match self.random.below(90) {
            0..12 => _ = self.send(false),
            12..45 => self.running.extend(self.swarm.start()),
            45..78 if !self.running.is_empty() => {
                let turn = self.running.swap_remove(self.random.below(self.running.len()));
                self.finish(turn);
            }
            78..86 if !self.running.is_empty() => {
                let turn = self.running[self.random.below(self.running.len())].id;
                let time = self.time + self.random.below(20) as u64;
                self.asked.push(self.swarm.act(turn, turn, time).expect("still running"));
            }
            86..90 => {
                self.time += self.random.below(10) as u64;
                self.carry_out(self.time);
            }
            _ => {}
        }
    }

    fn finish(&mut self, turn: Turn) {
        let note = *self.swarm.payload(turn.msg).expect("being handled");
        let (state, sends) = handle(self.agents(), *self.swarm.state(turn.agent), note);
        assert!(self.swarm.finish(turn.id, state, sends), "nobody undid this turn");
        self.tally.turns += 1;
    }

    fn carry_out(&mut self, now: u64) {
        while let Some((id, _)) = self.swarm.next_action(now) {
            assert!(self.carried_out.insert(id), "an action was carried out twice");
        }
    }

    /// What a message caused: the messages, and the turns in which they were read or
    /// which came after one of those.
    fn effects(&self, msg: MsgId) -> (HashSet<MsgId>, HashSet<Turn>) {
        let (mut messages, mut turns) = (HashSet::new(), HashSet::new());
        let mut left: Vec<MsgId> = Vec::from([msg]);
        while let Some(msg) = left.pop() {
            if self.swarm.payload(msg).is_none() || !messages.insert(msg) {
                continue;
            }
            let history: Vec<Turn> =
                self.swarm.recipient(msg).into_iter().flat_map(|a| self.swarm.history(a)).collect();
            let Some(place) = history.iter().position(|turn| turn.msg == msg) else {
                continue;
            };
            for turn in &history[..=place] {
                turns.insert(*turn);
                left.extend(self.swarm.sent(turn.id));
            }
        }
        (messages, turns)
    }

    /// Undo a message, and compare what the swarm says it did with what it should do.
    fn undo(&mut self, msg: MsgId) {
        let (messages, turns) = self.effects(msg);
        let undone = self.swarm.undo(msg).expect("picked from those that are remembered");

        assert!(undone.messages.is_empty() || undone.messages[0] == msg);
        assert_eq!(undone.messages.len(), messages.len());
        assert!(undone.messages.iter().all(|msg| messages.contains(msg)));
        assert!(undone.messages.iter().all(|msg| self.swarm.payload(*msg).is_none()));
        assert_eq!(undone.turns + undone.cancel.len(), turns.len(), "too much or too little");
        let agents: BTreeSet<AgentId> = turns.iter().map(|turn| turn.agent).collect();
        assert!(undone.agents.iter().eq(&agents));
        let harmless = turns.iter().filter(|turn| !messages.contains(&turn.msg));
        assert_eq!(undone.again, harmless.count());
        assert!(undone.prevented.iter().all(|id| !self.carried_out.contains(id)));
        for id in &undone.carried_out {
            assert!(self.carried_out.contains(id) && self.too_late.insert(*id));
        }
        for turn in &undone.cancel {
            let place = self.running.iter().position(|running| running == turn);
            self.running.swap_remove(place.expect("only running turns need to be cancelled"));
            // An agent that doesn't notice in time has no effect.
            let late = [(0, Note { number: 0, hops: 9, tainted: true })];
            assert!(!self.swarm.finish(turn.id, Memory { sum: 1, tainted: true }, late));
            assert!(self.swarm.act(turn.id, turn.id, 0).is_none());
        }
        self.tally.undone_messages += undone.messages.len();
        self.tally.cancelled_turns += undone.cancel.len();
        self.tally.prevented_actions += undone.prevented.len();
        self.tally.late_undos += undone.carried_out.len();
    }

    /// A bad message arrives and spreads. Someone notices one of its effects, finds where
    /// it began and undoes that. Not a trace of it may be left.
    fn an_outbreak(&mut self) {
        let origin = self.send(true);
        for _ in 0..self.random.below(80) {
            self.step();
        }
        let is_bad = |_, note: &Note| note.tainted;
        let bad: Vec<MsgId> =
            self.swarm.messages().filter(|(_, note)| note.tainted).map(|(msg, _)| msg).collect();
        let noticed = bad[self.random.below(bad.len())];
        let path = self.swarm.trace(noticed, is_bad);
        assert_eq!((path[0], path[path.len() - 1]), (noticed, origin), "the trace went astray");

        self.undo(origin);
        assert!(bad.iter().all(|msg| self.swarm.payload(*msg).is_none()));
        assert!((0..self.agents()).all(|agent| !self.swarm.state(agent as AgentId).tainted));
        self.audit();
    }

    /// Let everyone finish. Nobody may be left waiting.
    fn settle(&mut self) {
        loop {
            self.running.extend(self.swarm.start());
            let Some(turn) = self.running.pop() else {
                break;
            };
            self.finish(turn);
        }
        self.audit();
        for agent in 0..self.agents() as AgentId {
            assert!(!self.swarm.is_busy(agent) && self.swarm.inbox(agent).next().is_none());
        }
        // Everything that was asked for in a turn that counts gets done, and nothing else,
        // except what the swarm said was too late to prevent.
        self.carry_out(u64::MAX);
        let turns: HashSet<TurnId> = (0..self.agents() as AgentId)
            .flat_map(|agent| self.swarm.history(agent))
            .map(|turn| turn.id)
            .collect();
        for id in &self.asked {
            let Some((_, turn)) = self.swarm.action(*id) else {
                continue;
            };
            if self.swarm.before(turn).is_some() {
                let expected = turns.contains(&turn) || self.too_late.contains(id);
                assert_eq!(self.carried_out.contains(id), expected);
            }
        }
    }

    /// Any message that isn't forgotten, but perhaps one that was undone.
    fn any_message(&mut self) -> Option<MsgId> {
        let (count, _) = self.swarm.remembered();
        let newest = self.swarm.next_message().get() - 1;
        let number = (count > 0).then(|| newest - self.random.below(count) as u64)?;
        Some(NonZeroU64::new(number)?.into())
    }

    /// Check the whole swarm:
    ///
    /// 1. Every agent remembers exactly what follows from the messages in its history.
    /// 2. Every turn in a history sent exactly what it should have.
    /// 3. No message is left whose sender's turn was undone.
    /// 4. Every other message is in one place: handled, being handled, or in an inbox.
    /// 5. Every agent has read its messages in the order they were sent.
    fn audit(&self) {
        let swarm = &self.swarm;
        let mut turns = HashSet::new();
        let mut places: Vec<(MsgId, AgentId)> = Vec::new();
        for agent in 0..self.agents() as AgentId {
            // The latest first.
            let mut read: Vec<MsgId> = swarm.inbox(agent).collect();
            read.reverse();
            let mut after = *swarm.state(agent);
            for turn in swarm.history(agent) {
                turns.insert(turn.id);
                read.push(turn.msg);
                let before = *swarm.before(turn.id).unwrap();
                if self.running.contains(&turn) {
                    assert!(swarm.is_busy(agent));
                    assert_eq!(before, after, "a running turn must not have changed anything");
                    assert_eq!(swarm.sent(turn.id).count(), 0);
                } else if let Some(note) = swarm.payload(turn.msg) {
                    let (expected, sends) = handle(self.agents(), before, *note);
                    assert_eq!(after, expected, "agent {agent} remembers something else");
                    assert_eq!(swarm.sent(turn.id).count(), sends.len());
                    for (msg, (to, note)) in swarm.sent(turn.id).zip(sends) {
                        // Someone may have undone just this one.
                        if let Some(sent) = swarm.payload(msg) {
                            assert_eq!((swarm.recipient(msg), *sent), (Some(to), note));
                        }
                    }
                }
                after = before;
            }
            assert!(read.is_sorted_by(|a, b| a > b), "agent {agent} reads out of order");
            places.extend(read.into_iter().map(|msg| (msg, agent)));
        }
        assert!(self.running.iter().all(|turn| turns.contains(&turn.id)));

        // Turns can be remembered for longer than their messages.
        places.retain(|(msg, _)| swarm.recipient(*msg).is_some());
        places.sort_unstable();
        let expected: Vec<_> = swarm
            .messages()
            .map(|(msg, _)| (msg, swarm.recipient(msg).expect("just listed")))
            .collect();
        assert_eq!(places, expected, "a message is lost, or in two places");
        for (msg, _) in places {
            if let Some(sender) = swarm.sender(msg) {
                assert!(turns.contains(&sender.id), "its sender was undone, and it wasn't");
            }
        }
    }
}
