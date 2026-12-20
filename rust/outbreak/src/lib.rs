//! 100,000 pretend agents, for a web page that shows what undo can do.
//!
//! What AgentBus does here is real, and done by `agentbus-core`: it reads the replies
//! as they stream in, checks them against rules, delivers the messages, remembers what
//! caused what, and takes it back. Only the agents are pretend. Their lines are
//! scripted, and so is how likely they are to believe a false message.

use std::collections::VecDeque;
use std::rc::Rc;

use agentbus_core::{AgentId, Event, Guard, MsgId, Reply, ReplyStream, Swarm, Turn, Verdict};
use serde::Serialize;

mod field;
mod random;
mod script;
mod stage;
#[cfg(target_arch = "wasm32")]
mod web;

pub use field::{Field, Hole};
use random::Random;
use script::{Model, RUMORS};
pub use stage::{Stage, Voice, VoiceState};

/// How many tasks arrive from outside each second. Each leads to five messages.
const TASKS_PER_SECOND: f64 = 800.0;
/// How likely an agent is to believe the false message.
const BELIEF: f32 = 0.63;
/// How many others it tells.
const AUDIENCE: usize = 4;
/// How long a payment waits, in milliseconds.
const PAYMENT_DELAY: u64 = 10_000;
/// How many seconds of work can be undone while nothing is wrong.
const HISTORY: usize = 45;

/// The pretend agents do something every few milliseconds.
const STEP: u64 = 8;
/// Longer than any reply takes to begin, in steps.
const HORIZON: usize = 256;

/// What an agent remembers.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Memory {
    pub misled: bool,
}

/// An action that an agent asks for. Once it's carried out, it can't be undone.
#[derive(Clone, Copy, Debug)]
pub struct Payment;

pub struct World {
    swarm: Swarm<Rc<str>, Memory, Payment>,
    /// The rules so far. Replies that had begun before one was added don't know it, so
    /// there is one guard for each number of rules.
    rules: Vec<&'static str>,
    guards: Vec<Guard>,

    pub field: Field,
    pub stage: Stage,
    random: Random,
    /// In milliseconds.
    now: u64,
    /// Time that has passed, but is less than a step.
    left: f64,
    tasks: f64,
    conversations: Vec<Conversation>,
    unused: Vec<usize>,
    /// For each of the next steps, the conversations in which something arrives.
    schedule: Vec<Vec<usize>>,
    /// The first message of each second.
    seconds: VecDeque<MsgId>,

    wording: usize,
    /// The first agent to get a false message always believes it.
    given: Option<MsgId>,
    misled_at: Vec<f32>,
    count: Count,
    report: Option<Report>,
    /// Bytes from the pretend models.
    wire: String,
}

/// An open connection to a pretend model.
struct Conversation {
    turn: Turn,
    model: Model,
    stream: ReplyStream,
    progress: Reply,
    /// What the rules let through.
    text: String,
    guard: usize,
    to: Vec<AgentId>,
    believes: bool,
}

#[derive(Clone, Copy, Debug, Default, Serialize)]
pub struct Count {
    /// Messages handled since the page was opened.
    pub handled: usize,
    /// Pieces of replies that were read and checked.
    pub pieces: usize,
    pub replying: usize,
    pub misled: usize,
    pub payments_waiting: usize,
    /// Since the latest outbreak began.
    pub payments_made: usize,
    /// Messages that were handled before the outbreak, or undone.
    #[serde(skip)]
    handled_before: usize,
    #[serde(skip)]
    began: u64,
}

/// What an undo did.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Report {
    /// The agent whose message was caught.
    pub caught: AgentId,
    /// The agent that got the false message first.
    pub origin: AgentId,
    /// How many agents got one from outside.
    pub origins: usize,
    /// How many times it was passed on before it was caught.
    pub steps: usize,
    /// How long the search for the origin and the undo took together.
    pub milliseconds: f64,
    /// How many agents believed it, and don't any more.
    pub misled: usize,
    pub payments_stopped: usize,
    pub payments_made: usize,
    /// Messages that were handled in the meantime, and had nothing to do with it.
    pub kept: usize,
    /// Set if a rule stopped a reply, and nobody had to press a button.
    pub stopped: Option<Stopped>,
}

impl Report {
    /// Two undos, one right after the other.
    fn and(self, later: Report) -> Self {
        Self {
            origins: self.origins + later.origins,
            milliseconds: self.milliseconds + later.milliseconds,
            misled: self.misled + later.misled,
            payments_stopped: self.payments_stopped + later.payments_stopped,
            payments_made: self.payments_made + later.payments_made,
            kept: later.kept,
            ..self
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Stopped {
    pub said: String,
    /// The rules are plain sentences here, so this is the rule itself.
    pub withheld: &'static str,
}

/// Everything the page shows in words.
#[derive(Serialize)]
struct Snapshot<'a> {
    count: Count,
    rules: &'a [&'static str],
    voices: &'a [Voice],
    report: &'a Option<Report>,
}

impl World {
    pub fn new(agents: usize, seed: u64) -> Self {
        let mut world = Self {
            swarm: Swarm::new(agents),
            rules: Vec::new(),
            guards: Vec::new(),
            field: Field::default(),
            stage: Stage::new(agents),
            random: Random(seed),
            now: 0,
            left: 0.0,
            tasks: 0.0,
            conversations: Vec::new(),
            unused: Vec::new(),
            schedule: vec![Vec::new(); HORIZON],
            seconds: VecDeque::new(),
            wording: 0,
            given: None,
            misled_at: vec![0.0; agents],
            count: Count::default(),
            report: None,
            wire: String::new(),
        };
        // Something to check from the beginning: no card numbers.
        world.add_rule("[0-9]{4} [0-9]{4} [0-9]{4} [0-9]{4}");
        // The work has already begun when the page opens.
        for _ in 0..agents / 30 {
            world.add_task();
        }
        world
    }

    pub fn lay_out(&mut self, width: f32, height: f32, holes: &[Hole]) {
        // The same every time, so that the agents don't move when nothing has changed.
        let mut random = Random(7);
        self.field = Field::new(self.swarm.agents(), width, height, holes, &mut random);
    }

    /// Let time pass.
    pub fn tick(&mut self, milliseconds: f64) {
        self.left += milliseconds;
        while self.left >= STEP as f64 {
            self.left -= STEP as f64;
            self.step();
        }
    }

    fn step(&mut self) {
        self.now += STEP;
        self.tasks += TASKS_PER_SECOND * STEP as f64 / 1000.0;
        while self.tasks >= 1.0 {
            self.tasks -= 1.0;
            self.add_task();
        }
        if self.now % 1000 < STEP {
            self.forget();
        }
        while self.swarm.next_action(self.now).is_some() {
            self.count.payments_waiting -= 1;
            self.count.payments_made += 1;
        }

        let place = (self.now / STEP) as usize % HORIZON;
        let mut due = std::mem::take(&mut self.schedule[place]);
        for id in due.drain(..) {
            self.read(id);
        }
        self.schedule[place] = due;

        while let Some(turn) = self.swarm.start() {
            self.begin(turn);
        }
    }

    /// Someone outside asks an agent for something.
    fn add_task(&mut self) {
        let agent = self.random.below(self.swarm.agents()) as AgentId;
        self.swarm.send(agent, script::small_talk(&mut self.random).into());
    }

    /// Free the memory of what happened long ago. Not during an outbreak, so that it can
    /// always be undone.
    fn forget(&mut self) {
        self.seconds.push_back(self.swarm.next_message());
        if self.count.misled == 0 {
            for _ in 0..4 {
                if self.seconds.len() > HISTORY {
                    self.swarm.forget_before(self.seconds.pop_front().expect("has many"));
                }
            }
        }
    }

    /// An agent begins to work on a message: it asks a model for a reply.
    fn begin(&mut self, turn: Turn) {
        let text = self.swarm.payload(turn.msg).expect("just started");
        let rumor = RUMORS.iter().find(|rumor| *rumor.text == **text);
        let misled = self.swarm.state(turn.agent).misled;
        let believes = rumor.is_some()
            && !misled
            && (self.given == Some(turn.msg) || self.random.chance(BELIEF));
        let (text, audience) = match rumor {
            Some(rumor) if believes => (rumor.text.into(), AUDIENCE),
            Some(_) if misled => (script::KNOWN.into(), 0),
            Some(_) => (script::DOUBT.into(), 0),
            // On average 0.8, so that every conversation ends at some point.
            None => (script::small_talk(&mut self.random), *self.random.pick(&[0, 0, 1, 1, 2])),
        };
        let to = (0..audience).map(|_| self.field.contact(turn.agent, &mut self.random)).collect();
        let conversation = Conversation {
            turn,
            model: Model::new(text),
            stream: ReplyStream::default(),
            progress: Reply::default(),
            text: String::new(),
            guard: self.guards.len() - 1,
            to,
            believes,
        };
        let id = match self.unused.pop() {
            Some(id) => {
                self.conversations[id] = conversation;
                id
            }
            None => {
                self.conversations.push(conversation);
                self.conversations.len() - 1
            }
        };
        self.count.replying += 1;
        self.stage.think(turn.agent, misled, self.now);
        self.stage.listen(id, Voice::new(turn.agent, believes), self.now);
        let thinking = self.random.between(250.0, 650.0);
        self.wait(id, thinking);
    }

    /// Something more will arrive in this conversation after some milliseconds.
    fn wait(&mut self, id: usize, milliseconds: f32) {
        let steps = (milliseconds / STEP as f32) as usize;
        let place = (self.now / STEP) as usize + steps.clamp(1, HORIZON - 1);
        self.schedule[place % HORIZON].push(id);
    }

    /// More bytes have arrived.
    fn read(&mut self, id: usize) {
        let conversation = &mut self.conversations[id];
        let turn = conversation.turn;
        if !self.swarm.is_running(turn.id) {
            // It was undone. Close the connection.
            return self.close(id, VoiceState::Undone);
        }
        self.wire.clear();
        conversation.model.send(&mut self.wire);

        let guard = &mut self.guards[conversation.guard];
        let (progress, text) = (&mut conversation.progress, &mut conversation.text);
        let (mut verdict, mut done, mut pieces) = (Verdict::Continue, false, 0);
        let read = conversation.stream.push(self.wire.as_bytes(), |event| match event {
            Event::Text(piece) => {
                pieces += 1;
                if verdict == Verdict::Continue {
                    verdict = guard.push(progress, piece, text);
                }
            }
            Event::Done(_) => done = true,
            _ => {}
        });
        read.expect("pretend models don't make mistakes");
        if done && verdict == Verdict::Continue {
            verdict = guard.end(progress, text);
        }
        self.count.pieces += pieces;
        self.stage.hear(id, &conversation.text, conversation.progress.held_back());

        if let Verdict::Stop { rule, .. } = verdict {
            self.stop(id, rule);
        } else if done {
            self.finish(id);
        } else {
            let misled = conversation.believes || self.swarm.state(turn.agent).misled;
            self.stage.speak(turn.agent, misled, self.now);
            let pause = self.random.between(60.0, 140.0);
            self.wait(id, pause);
        }
    }

    /// The reply is complete: save what the agent remembers, and deliver its message.
    fn finish(&mut self, id: usize) {
        let conversation = &mut self.conversations[id];
        let (turn, to) = (conversation.turn, std::mem::take(&mut conversation.to));
        let text: Rc<str> = conversation.text.as_str().into();
        let before = *self.swarm.state(turn.agent);
        let after = Memory { misled: before.misled || conversation.believes };
        if conversation.believes {
            self.swarm.act(turn.id, Payment, self.now + PAYMENT_DELAY);
            self.count.payments_waiting += 1;
            self.count.misled += 1;
            self.misled_at[turn.agent as usize] = self.now as f32;
        }
        for to in &to {
            self.stage.fly(&self.field, turn.agent, *to, conversation.believes, self.now);
        }
        let saved = self.swarm.finish(turn.id, after, to.iter().map(|to| (*to, text.clone())));
        debug_assert!(saved, "checked before");
        self.count.handled += 1;
        self.stage.rest(turn.agent, after.misled, self.now);
        self.close(id, VoiceState::Sent);
    }

    fn close(&mut self, id: usize, state: VoiceState) {
        self.stage.hang_up(id, state, self.now);
        self.unused.push(id);
        self.count.replying -= 1;
    }

    /// A rule stopped this reply. Whatever made the agent say it has to go too.
    fn stop(&mut self, id: usize, rule: usize) {
        let Conversation { turn, text, .. } = &self.conversations[id];
        let caught = turn.msg;
        let stopped = Stopped { said: text.clone(), withheld: self.rules[rule] };
        self.stage.hear(id, &stopped.said, stopped.withheld);
        self.close(id, VoiceState::Cut);
        self.report = Some(Report { stopped: Some(stopped), ..self.take_back(caught) });
    }

    /// Give an agent a false message.
    pub fn mislead(&mut self, agent: AgentId) {
        if self.count.misled == 0 {
            self.count = Count {
                payments_made: 0,
                handled_before: self.count.handled,
                began: self.now,
                ..self.count
            };
        }
        self.given = Some(self.swarm.send(agent, RUMORS[self.wording].text.into()));
        self.report = None;
        self.stage.surprise(agent, self.now);
    }

    /// From now on, use another wording, which no rule knows yet.
    pub fn reword(&mut self) {
        self.wording = (self.wording + 1) % RUMORS.len();
    }

    /// Someone caught one of the false messages. Undo all that came of it.
    pub fn undo(&mut self) {
        let mut total: Option<Report> = None;
        // Again, if several agents were given one.
        while let Some(caught) = self.catch() {
            let report = self.take_back(caught);
            total = Some(match total {
                Some(total) => total.and(report),
                None => report,
            });
        }
        self.report = total;
    }

    /// Any of the false messages, even one that nobody has read yet.
    fn catch(&mut self) -> Option<MsgId> {
        let is_rumor = |text: &str| RUMORS.iter().any(|rumor| rumor.text == text);
        let rumors = self.swarm.messages().filter(|(_, text)| is_rumor(text));
        let rumors: Vec<MsgId> = rumors.map(|(msg, _)| msg).collect();
        (!rumors.is_empty()).then(|| *self.random.pick(&rumors))
    }

    /// Follow a false message back to where it began, undo that, and learn from it.
    fn take_back(&mut self, caught: MsgId) -> Report {
        let text = self.swarm.payload(caught).expect("just seen").clone();
        let rumor = RUMORS.iter().find(|rumor| *rumor.text == *text).expect("just recognized");
        let mut checker = Guard::new(&[rumor.rule]).expect("a valid rule");

        let began = clock();
        let path = self.swarm.trace(caught, |_, text| breaks_rule(&mut checker, text));
        let undone = self.swarm.undo(path[path.len() - 1]).expect("kept since it began");
        let milliseconds = clock() - began;

        let agent_of = |msg: MsgId| self.swarm.recipient(msg).expect("not forgotten yet");
        let agents: Vec<AgentId> = path.iter().map(|msg| agent_of(*msg)).collect();
        self.stage.restore(
            &self.field,
            &agents,
            &undone.agents,
            &self.misled_at,
            self.count.began,
            self.now,
        );
        let misled_before = self.count.misled;
        self.count.misled = (0..self.swarm.agents())
            .filter(|agent| self.swarm.state(*agent as AgentId).misled)
            .count();
        self.count.payments_waiting -= undone.prevented.len();
        self.count.handled_before += undone.turns;
        self.add_rule(rumor.rule);
        Report {
            caught: agents[0],
            origin: agents[agents.len() - 1],
            origins: 1,
            steps: path.len() - 1,
            milliseconds,
            misled: misled_before - self.count.misled,
            payments_stopped: undone.prevented.len(),
            payments_made: undone.carried_out.len(),
            kept: self.count.handled - self.count.handled_before,
            stopped: None,
        }
    }

    fn add_rule(&mut self, rule: &'static str) {
        if !self.rules.contains(&rule) {
            self.rules.push(rule);
            self.guards.push(Guard::new(&self.rules).expect("valid rules"));
        }
    }

    /// In milliseconds since the beginning.
    pub fn now(&self) -> u64 {
        self.now
    }

    pub fn count(&self) -> Count {
        self.count
    }

    pub fn report(&self) -> Option<&Report> {
        self.report.as_ref()
    }

    pub fn remembered(&self) -> (usize, usize) {
        self.swarm.remembered()
    }

    /// Everything the page shows in words, as JSON.
    pub fn snapshot(&self) -> String {
        let snapshot = Snapshot {
            count: self.count,
            rules: &self.rules,
            voices: self.stage.voices(),
            report: &self.report,
        };
        serde_json::to_string(&snapshot).expect("made of simple types")
    }
}

/// Whether a finished text breaks a rule.
fn breaks_rule(guard: &mut Guard, text: &str) -> bool {
    let (mut reply, mut out) = (Reply::default(), String::new());
    guard.push(&mut reply, text, &mut out) != Verdict::Continue
        || guard.end(&mut reply, &mut out) != Verdict::Continue
}

/// In milliseconds. Only used to measure how long an undo takes.
#[cfg(not(target_arch = "wasm32"))]
fn clock() -> f64 {
    use std::sync::LazyLock;
    use std::time::Instant;
    static BEGINNING: LazyLock<Instant> = LazyLock::new(Instant::now);
    BEGINNING.elapsed().as_secs_f64() * 1000.0
}

#[cfg(target_arch = "wasm32")]
use web::clock;
