//! What the page draws, and which conversations it shows in words.

use agentbus_core::AgentId;
use serde::Serialize;

use crate::field::{Field, Point};

/// How many lines between agents are kept for drawing.
const FLIGHTS: usize = 8192;
const VOICES: usize = 3;
/// How long a conversation stays on the page after its end, in milliseconds.
const LINGER: u64 = 1500;

/// What an agent is doing. Together with the time when it began to, this is all the
/// page needs to draw it. Add `MISLED` if the agent believes the false message.
#[derive(Clone, Copy)]
#[repr(u32)]
enum Look {
    Rest = 0,
    Think = 1,
    Speak = 2,
    /// It was set back. The time can be in the future: until then, it looks misled.
    Restored = 3,
}
const MISLED: u32 = 4;

/// A line from one agent to another, along which a message flies.
#[derive(Clone, Copy, Debug, Default)]
#[repr(C)]
pub struct Flight {
    from: Point,
    to: Point,
    /// In seconds.
    at: f32,
    /// 0 for everyday messages, 1 for false ones, 2 for the way back to the origin.
    kind: f32,
}

pub struct Stage {
    /// For each agent, its look in the lowest three bits, and above that the time in
    /// milliseconds.
    pub looks: Vec<u32>,
    flights: Vec<Flight>,
    next_flight: usize,
    voices: Vec<Voice>,
}

/// A conversation that the page shows in words.
#[derive(Clone, Debug, Default, Serialize)]
pub struct Voice {
    pub agent: AgentId,
    /// What it has said so far.
    pub said: String,
    /// What the rules hold back, because it could be the beginning of something bad.
    pub held: String,
    pub is_false: bool,
    pub state: VoiceState,
    #[serde(skip)]
    conversation: Option<usize>,
    #[serde(skip)]
    ended: u64,
}

impl Voice {
    pub fn new(agent: AgentId, is_false: bool) -> Self {
        Self { agent, is_false, ..Self::default() }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize)]
pub enum VoiceState {
    #[default]
    Speaking,
    Sent,
    Cut,
    Undone,
}

impl Stage {
    pub fn new(agents: usize) -> Self {
        Self {
            looks: vec![0; agents],
            flights: Vec::new(),
            next_flight: 0,
            voices: vec![Voice { state: VoiceState::Sent, ..Voice::default() }; VOICES],
        }
    }

    pub fn flights(&self) -> &[Flight] {
        &self.flights
    }

    pub fn voices(&self) -> &[Voice] {
        &self.voices
    }

    fn look(&mut self, agent: AgentId, look: Look, misled: bool, time: u64) {
        let misled = if misled { MISLED } else { 0 };
        self.looks[agent as usize] = (time as u32) << 3 | misled | look as u32;
    }

    pub fn think(&mut self, agent: AgentId, misled: bool, now: u64) {
        self.look(agent, Look::Think, misled, now);
    }

    pub fn speak(&mut self, agent: AgentId, misled: bool, now: u64) {
        self.look(agent, Look::Speak, misled, now);
    }

    pub fn rest(&mut self, agent: AgentId, misled: bool, now: u64) {
        self.look(agent, Look::Rest, misled, now);
    }

    /// Someone gave this agent a false message.
    pub fn surprise(&mut self, agent: AgentId, now: u64) {
        self.look(agent, Look::Rest, true, now);
    }

    /// A message is on its way.
    pub fn fly(&mut self, field: &Field, from: AgentId, to: AgentId, is_false: bool, now: u64) {
        let place = |agent: AgentId| field.places.get(agent as usize).copied().unwrap_or_default();
        let kind = if is_false { 1.0 } else { 0.0 };
        self.add(Flight { from: place(from), to: place(to), at: now as f32 / 1000.0, kind });
    }

    fn add(&mut self, flight: Flight) {
        if self.flights.len() < FLIGHTS {
            self.flights.push(flight);
        } else {
            self.flights[self.next_flight] = flight;
            self.next_flight = (self.next_flight + 1) % FLIGHTS;
        }
    }

    /// Show how everything goes back to how it was: first the way to the origin, then
    /// the agents, from the one misled last to the first.
    pub fn restore(
        &mut self,
        field: &Field,
        path: &[AgentId],
        agents: &[AgentId],
        misled_at: &[f32],
        began: u64,
        now: u64,
    ) {
        let hop = (900.0 / path.len() as f32).min(140.0);
        for (i, pair) in path.windows(2).enumerate() {
            let place = |agent: AgentId| field.places[agent as usize];
            let at = (now as f32 + i as f32 * hop) / 1000.0;
            self.add(Flight { from: place(pair[0]), to: place(pair[1]), at, kind: 2.0 });
        }
        let begin = now as f32 + hop * path.len() as f32;
        let duration = (now - began).max(1) as f32;
        for agent in agents {
            if self.looks[*agent as usize] & MISLED == 0 {
                // It had only begun to read.
                self.look(*agent, Look::Rest, false, now);
                continue;
            }
            // Some were just about to pass it on. They go first.
            let since = misled_at[*agent as usize];
            let age = if since < began as f32 { 0.0 } else { now as f32 - since };
            let time = begin + 1300.0 * age / duration;
            self.look(*agent, Look::Restored, false, time as u64);
        }
        for voice in self.voices.iter_mut().filter(|voice| voice.is_false) {
            if voice.state != VoiceState::Cut {
                (voice.state, voice.conversation, voice.ended) = (VoiceState::Undone, None, now);
            }
        }
    }

    /// A conversation begins. Show it if there is room, or if it is about the false
    /// message and something else could make way.
    pub fn listen(&mut self, conversation: usize, voice: Voice, now: u64) {
        let free = |shown: &Voice| shown.conversation.is_none() && shown.ended + LINGER < now;
        let place = self.voices.iter().position(free).or_else(|| {
            let other = self.voices.iter().position(|shown| !shown.is_false);
            other.filter(|_| voice.is_false)
        });
        if let Some(place) = place {
            self.voices[place] = Voice { conversation: Some(conversation), ..voice };
        }
    }

    /// The conversation goes on, if it is one that the page shows.
    pub fn hear(&mut self, conversation: usize, said: &str, held: &str) {
        if let Some(voice) = self.voice(conversation) {
            voice.said.replace_range(.., said);
            voice.held.replace_range(.., held);
        }
    }

    pub fn hang_up(&mut self, conversation: usize, state: VoiceState, now: u64) {
        if let Some(voice) = self.voice(conversation) {
            (voice.state, voice.conversation, voice.ended) = (state, None, now);
        }
    }

    fn voice(&mut self, conversation: usize) -> Option<&mut Voice> {
        self.voices.iter_mut().find(|voice| voice.conversation == Some(conversation))
    }
}
