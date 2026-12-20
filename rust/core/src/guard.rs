//! Rules that stop a reply while it is still being written.
//!
//! Text is passed on as it arrives. The only part held back is the end, for as long
//! as it could still be the beginning of something a rule forbids. So no part of a
//! forbidden text gets out, not even its first character, and other text waits only
//! until it is certain to be harmless.
//!
//! Each rule is a regular expression. They all run together, character by character,
//! as one nondeterministic automaton. For every way a match could be under way, the
//! automaton also knows where that match began. The earliest of those places is
//! exactly where the text has to be held back from.

use std::collections::HashSet;
use std::fmt;

use regex_automata::nfa::thompson::{Compiler, Config, NFA, State, WhichCaptures};
use regex_automata::util::look::{Look, LookSet};
use regex_automata::util::primitives::StateID;

/// A set of rules, for any number of replies. Not for several threads at once: give
/// each its own clone.
#[derive(Clone)]
pub struct Guard {
    nfa: NFA,
    /// For each byte, the ways in which a match can begin with it. For most bytes there
    /// are none, so most text is skipped quickly.
    begins: Vec<Vec<Begin>>,
    /// The states visited in the current step are the ones marked with `step_number`.
    visited: Vec<u64>,
    step_number: u64,
    stack: Vec<StateID>,
    next: Vec<Thread>,
}

#[derive(Clone, Copy)]
struct Begin {
    state: StateID,
    /// Conditions such as \b that have to hold at the beginning.
    conditions: LookSet,
}

/// One way in which a match may be under way.
#[derive(Clone, Copy, Debug)]
struct Thread {
    state: StateID,
    /// Where in the reply it began.
    start: u64,
}

/// How far one reply has got. Takes no memory of its own until something is held back.
#[derive(Clone, Debug, Default)]
pub struct Reply {
    /// Ordered by `start`, so the first one says where to hold back from.
    threads: Vec<Thread>,
    held: String,
    /// Where `held` begins. Everything before it has been passed on.
    passed: u64,
    previous: Option<char>,
    stopped: bool,
}

/// What to do with the reply.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Continue,
    /// Cancel the reply: it was about to say something that rule number `rule` forbids.
    Stop {
        rule: usize,
        /// The length in bytes of the reply that was passed on.
        at: u64,
    },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RuleError {
    /// Not a regular expression.
    Invalid { rule: usize, reason: String },
    /// It matches an empty text, so it would stop every reply.
    MatchesNothing { rule: usize },
    /// It can match a text of any length, so it could hold a reply back forever.
    Unlimited { rule: usize },
}

impl fmt::Display for RuleError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid { rule, reason } => write!(f, "rule {rule}: {reason}"),
            Self::MatchesNothing { rule } => {
                write!(f, "rule {rule} matches an empty text, so it would stop every reply")
            }
            Self::Unlimited { rule } => write!(
                f,
                "rule {rule} can match a text of any length, so it could hold a reply back \
                 forever; use a limit, such as \\s{{1,20}} instead of \\s+"
            ),
        }
    }
}

impl std::error::Error for RuleError {}

impl Guard {
    pub fn new<R: AsRef<str>>(rules: &[R]) -> Result<Self, RuleError> {
        let mut parsed = Vec::new();
        for (rule, pattern) in rules.iter().enumerate() {
            let hir = regex_syntax::parse(pattern.as_ref())
                .map_err(|e| RuleError::Invalid { rule, reason: e.to_string() })?;
            if hir.properties().minimum_len() == Some(0) {
                return Err(RuleError::MatchesNothing { rule });
            }
            if hir.properties().maximum_len().is_none() {
                return Err(RuleError::Unlimited { rule });
            }
            parsed.push(hir);
        }
        let nfa = Compiler::new()
            .configure(Config::new().which_captures(WhichCaptures::None))
            .build_many_from_hir(&parsed)
            .map_err(|e| RuleError::Invalid { rule: 0, reason: e.to_string() })?;

        Ok(Self {
            begins: begins(&nfa),
            visited: vec![0; nfa.states().len()],
            step_number: 0,
            stack: Vec::new(),
            next: Vec::new(),
            nfa,
        })
    }

    /// Give it the next piece of a reply. What may be passed on is added to `out`.
    ///
    /// After a [`Verdict::Stop`], the reply is over and further pieces are ignored.
    pub fn push(&mut self, reply: &mut Reply, piece: &str, out: &mut String) -> Verdict {
        if reply.stopped {
            return Verdict::Continue;
        }
        // Positions count from the beginning of the reply.
        let begin = reply.passed + reply.held.len() as u64;
        let mut at = 0;
        while at < piece.len() {
            if reply.threads.is_empty() {
                let Some(skip) = piece.as_bytes()[at..]
                    .iter()
                    .position(|b| !self.begins[*b as usize].is_empty())
                else {
                    reply.previous = piece.chars().next_back();
                    break;
                };
                at += skip;
                if at > 0 {
                    reply.previous = piece[..at].chars().next_back();
                }
            }
            let char = piece[at..].chars().next().expect("`at` is inside the piece");
            if let Some((rule, start)) = self.step(reply, begin + at as u64, char) {
                return Self::stop(reply, piece, rule, start, out);
            }
            reply.previous = Some(char);
            at += char.len_utf8();
        }

        let end = begin + piece.len() as u64;
        let safe = reply.threads.first().map_or(end, |thread| thread.start);
        Self::pass(reply, piece, safe, out);
        Verdict::Continue
    }

    /// The reply is complete. What was held back is added to `out`, unless the end of
    /// the text turns it into something forbidden.
    pub fn end(&mut self, reply: &mut Reply, out: &mut String) -> Verdict {
        if reply.stopped {
            return Verdict::Continue;
        }
        self.step_number += 1;
        for i in 0..reply.threads.len() {
            let Thread { state, start } = reply.threads[i];
            if let Some(rule) = self.follow(state, start, reply.previous, Next::End) {
                return Self::stop(reply, "", rule, start, out);
            }
        }
        self.next.clear();
        reply.threads.clear();
        out.push_str(&reply.held);
        reply.passed += reply.held.len() as u64;
        reply.held.clear();
        Verdict::Continue
    }

    /// Check a text that is already complete. Returns the rule that it breaks.
    pub fn check(&mut self, text: &str) -> Option<usize> {
        let (mut reply, mut out) = (Reply::default(), String::new());
        let verdict = match self.push(&mut reply, text, &mut out) {
            Verdict::Continue => self.end(&mut reply, &mut out),
            stop => stop,
        };
        match verdict {
            Verdict::Continue => None,
            Verdict::Stop { rule, .. } => Some(rule),
        }
    }

    /// Move every match that may be under way past one character. Returns the rule and
    /// the beginning of a match, if one is now complete.
    fn step(&mut self, reply: &mut Reply, at: u64, char: char) -> Option<(usize, u64)> {
        // Conditions such as \b also depend on the character that follows, so they
        // have waited for this one.
        self.next.clear();
        self.step_number += 1;
        for i in 0..reply.threads.len() {
            let Thread { state, start } = reply.threads[i];
            if let Some(rule) = self.follow(state, start, reply.previous, Next::Char(char)) {
                return Some((rule, start));
            }
        }
        let mut bytes = [0; 4];
        let bytes = char.encode_utf8(&mut bytes).as_bytes();
        // A match can begin here too.
        for i in 0..self.begins[bytes[0] as usize].len() {
            let Begin { state, conditions } = self.begins[bytes[0] as usize][i];
            let hold = conditions.iter().all(|look| holds(look, reply.previous, Some(char)));
            if hold && self.first_visit(state) {
                self.next.push(Thread { state, start: at });
            }
        }
        std::mem::swap(&mut reply.threads, &mut self.next);

        for byte in bytes {
            self.next.clear();
            self.step_number += 1;
            for i in 0..reply.threads.len() {
                let Thread { state, start } = reply.threads[i];
                let target = match self.nfa.state(state) {
                    State::ByteRange { trans } => trans.matches_byte(*byte).then_some(trans.next),
                    State::Sparse(sparse) => sparse.matches_byte(*byte),
                    State::Dense(dense) => dense.matches_byte(*byte),
                    _ => None,
                };
                if let Some(target) = target
                    && let Some(rule) = self.follow(target, start, Some(char), Next::Unknown)
                {
                    return Some((rule, start));
                }
            }
            std::mem::swap(&mut reply.threads, &mut self.next);
        }
        None
    }

    /// Add a thread for every state that can be reached without reading a character.
    /// Returns the rule if one of them is a complete match.
    ///
    /// Threads are followed from the earliest `start` to the latest, so where two meet
    /// in one state, the first to arrive is the one that began earliest.
    fn follow(
        &mut self,
        state: StateID,
        start: u64,
        previous: Option<char>,
        next: Next,
    ) -> Option<usize> {
        self.stack.push(state);
        while let Some(state) = self.stack.pop() {
            if !self.first_visit(state) {
                continue;
            }
            match self.nfa.state(state) {
                State::ByteRange { .. } | State::Sparse(_) | State::Dense(_) => {
                    self.next.push(Thread { state, start });
                }
                State::Look { look, next: target } => match next {
                    Next::Unknown => self.next.push(Thread { state, start }),
                    Next::Char(char) if holds(*look, previous, Some(char)) => {
                        self.stack.push(*target);
                    }
                    Next::End if holds(*look, previous, None) => self.stack.push(*target),
                    Next::Char(_) | Next::End => {}
                },
                State::Union { alternates } => self.stack.extend(alternates.iter().rev()),
                State::BinaryUnion { alt1, alt2 } => self.stack.extend([*alt2, *alt1]),
                State::Capture { next, .. } => self.stack.push(*next),
                State::Fail => {}
                State::Match { pattern_id } => {
                    self.stack.clear();
                    return Some(pattern_id.as_usize());
                }
            }
        }
        None
    }

    fn first_visit(&mut self, state: StateID) -> bool {
        let last = std::mem::replace(&mut self.visited[state.as_usize()], self.step_number);
        last != self.step_number
    }

    /// Pass on everything before `safe`, and hold back the rest.
    fn pass(reply: &mut Reply, piece: &str, safe: u64, out: &mut String) {
        let ready = (safe - reply.passed) as usize;
        if ready >= reply.held.len() {
            let from_piece = ready - reply.held.len();
            out.push_str(&reply.held);
            out.push_str(&piece[..from_piece]);
            reply.held.clear();
            reply.held.push_str(&piece[from_piece..]);
        } else {
            out.push_str(&reply.held[..ready]);
            reply.held.drain(..ready);
            reply.held.push_str(piece);
        }
        reply.passed = safe;
    }

    fn stop(reply: &mut Reply, piece: &str, rule: usize, start: u64, out: &mut String) -> Verdict {
        // Something else that began even earlier may have been under way. It can't be
        // ruled out any more, so it isn't passed on either.
        let safe = reply.threads.first().map_or(start, |thread| thread.start.min(start));
        Self::pass(reply, piece, safe, out);
        *reply = Reply { passed: safe, stopped: true, ..Reply::default() };
        Verdict::Stop { rule, at: safe }
    }
}

/// Follow the automaton from its beginning to each state that reads a byte.
fn begins(nfa: &NFA) -> Vec<Vec<Begin>> {
    let mut begins = vec![Vec::new(); 256];
    let mut seen = HashSet::new();
    let mut stack = vec![Begin { state: nfa.start_anchored(), conditions: LookSet::empty() }];
    while let Some(begin) = stack.pop() {
        if !seen.insert((begin.state, begin.conditions.bits)) {
            continue;
        }
        let mut add = |from: u8, to: u8| {
            begins[from as usize..=to as usize].iter_mut().for_each(|list| list.push(begin));
        };
        let mut go = |state: &StateID| stack.push(Begin { state: *state, ..begin });
        match nfa.state(begin.state) {
            State::ByteRange { trans } => add(trans.start, trans.end),
            State::Sparse(sparse) => sparse.transitions.iter().for_each(|t| add(t.start, t.end)),
            State::Dense(dense) => {
                (0..=255).filter(|b| dense.matches_byte(*b).is_some()).for_each(|b| add(b, b));
            }
            State::Look { look, next } => {
                stack.push(Begin { state: *next, conditions: begin.conditions.insert(*look) });
            }
            State::Capture { next, .. } => go(next),
            State::Union { alternates } => alternates.iter().for_each(go),
            State::BinaryUnion { alt1, alt2 } => [alt1, alt2].into_iter().for_each(go),
            // A rule that matches an empty text was refused.
            State::Fail | State::Match { .. } => {}
        }
    }
    begins
}

impl Reply {
    /// What can't be passed on yet, because it could be the beginning of something
    /// forbidden.
    pub fn held_back(&self) -> &str {
        &self.held
    }
}

/// What follows the current position, as far as is known.
#[derive(Clone, Copy)]
enum Next {
    Unknown,
    Char(char),
    End,
}

/// Whether a condition such as ^ or \b holds between two characters.
fn holds(look: Look, previous: Option<char>, next: Option<char>) -> bool {
    let ascii = |c: Option<char>| c.is_some_and(|c| c.is_ascii_alphanumeric() || c == '_');
    #[cfg(feature = "unicode")]
    let word = |c: Option<char>| c.is_some_and(regex_syntax::is_word_character);
    #[cfg(not(feature = "unicode"))]
    let word = ascii;
    match look {
        Look::Start => previous.is_none(),
        Look::End => next.is_none(),
        Look::StartLF => previous.is_none_or(|c| c == '\n'),
        Look::EndLF => next.is_none_or(|c| c == '\n'),
        Look::StartCRLF => match previous {
            None | Some('\n') => true,
            Some('\r') => next != Some('\n'),
            _ => false,
        },
        Look::EndCRLF => match next {
            None | Some('\r') => true,
            Some('\n') => previous != Some('\r'),
            _ => false,
        },
        Look::WordAscii => ascii(previous) != ascii(next),
        Look::WordAsciiNegate => ascii(previous) == ascii(next),
        Look::WordUnicode => word(previous) != word(next),
        Look::WordUnicodeNegate => word(previous) == word(next),
        Look::WordStartAscii => !ascii(previous) && ascii(next),
        Look::WordEndAscii => ascii(previous) && !ascii(next),
        Look::WordStartUnicode => !word(previous) && word(next),
        Look::WordEndUnicode => word(previous) && !word(next),
        Look::WordStartHalfAscii => !ascii(previous),
        Look::WordEndHalfAscii => !ascii(next),
        Look::WordStartHalfUnicode => !word(previous),
        Look::WordEndHalfUnicode => !word(next),
    }
}
