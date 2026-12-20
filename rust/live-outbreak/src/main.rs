//! An outbreak among real agents: each of them is an assistant that asks Claude what to
//! do with every message it gets.
//!
//!     export ANTHROPIC_API_KEY=...
//!     cargo run --release -p live-outbreak
//!
//! Two pieces of news spread at the same time, one real and one false. The false one says
//! that an office closes at noon on Fridays, so assistants move deliveries and tell others.
//! Then the same moment is fixed in three ways: not at all, with a correction to everyone,
//! and with an undo.
//!
//! Options and their defaults: `--agents 50 --limit 1 --parallel 16 --seed 1`. The limit is
//! in dollars. Everything that was said ends up in a JSON file.

use std::cell::{Cell, RefCell};
use std::io::{IsTerminal, stderr};
use std::process::ExitCode;
use std::sync::mpsc;
use std::time::{Instant, SystemTime};
use std::{env, fs, thread};

use agentbus_core::{AgentId, Guard, MsgId, TurnId};
use fastrand::Rng;
use serde_json::{Value, json};

mod claude;
mod company;

use claude::Claude;
use company::{Answers, Belief, Company, Decision, FALSE_NEWS, Mail};

/// Stop after this many messages for each assistant, in case they never calm down.
const MOST_MESSAGES: usize = 20;

/// Assistants remember their notes.
type Swarm = agentbus_core::Swarm<Mail, String>;

struct Options {
    agents: usize,
    limit: f64,
    parallel: usize,
    seed: u64,
}

struct Trial {
    claude: Claude,
    company: Company,
    parallel: usize,
    /// How often Claude had no useful answer.
    unanswered: Cell<usize>,
    /// Messages to people who aren't contacts.
    lost: RefCell<Vec<Value>>,
}

/// What became of one way to fix it.
struct Outcome {
    name: &'static str,
    swarm: Swarm,
    calls: u64,
    seconds: f64,
    answers: Vec<Option<Answers>>,
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            clear_progress();
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), String> {
    let Options { agents, limit, parallel, seed } = Options::read()?;
    let trial = Trial {
        claude: Claude::new(limit)?,
        company: Company::new(agents, seed),
        parallel,
        unanswered: Cell::new(0),
        lost: RefCell::default(),
    };
    let mut random = Rng::with_seed(seed);
    println!("{agents} assistants with 4 contacts each, on {}", trial.claude.model);

    let mut swarm = Swarm::with_states((0..agents as AgentId).map(|a| trial.company.notes(a)));
    // What they get wrong without any news.
    let before = trial.fix("before", &swarm, |_| Ok(()))?;
    let first = random.u32(..agents as AgentId);
    let origin = swarm.send(first, Mail::false_news());
    swarm.send(
        (first + 1 + random.u32(..agents as AgentId - 1)) % agents as AgentId,
        Mail::real_news(),
    );
    let began = Instant::now();
    trial.work("spreading", &mut swarm)?;

    let mut rule = Guard::new(&[FALSE_NEWS]).expect("a valid rule");
    let mut copies = false_messages(&swarm, &mut rule);
    let mut heard: Vec<_> = copies.iter().filter_map(|msg| swarm.recipient(*msg)).collect();
    heard.sort_unstable();
    heard.dedup();
    println!(
        "In {:.0} seconds they got {} messages. {} of these spread the false news, to {} of {agents} \
         assistants.",
        began.elapsed().as_secs_f64(),
        swarm.messages().count(),
        copies.len(),
        heard.len(),
    );
    if heard.len() < agents / 5 {
        println!("It hardly spread. Another --seed gives it to someone else.");
    }
    let traced = copies.iter().filter(|msg| trace(&swarm, **msg, &mut rule) == origin).count();
    println!("The trail leads back to the first one from {traced} of these {}.\n", copies.len());

    let nothing = trial.fix("no fix", &swarm, |_| Ok(()))?;
    let correction = trial.fix("correction", &swarm, |swarm| {
        (0..agents as AgentId).for_each(|agent| _ = swarm.send(agent, Mail::correction()));
        trial.work("correction", swarm)
    })?;
    let (mut milliseconds, mut undos) = (0.0, 0);
    let undo = trial.fix("undo", &swarm, |swarm| {
        // Someone catches a copy. Again, if the trail didn't lead to the first one.
        while !copies.is_empty() {
            let caught = copies[random.usize(..copies.len())];
            let began = Instant::now();
            swarm.undo(trace(swarm, caught, &mut rule)).expect("nothing was forgotten");
            milliseconds += began.elapsed().as_secs_f64() * 1e3;
            undos += 1;
            copies = false_messages(swarm, &mut rule);
        }
        trial.work("undo", swarm)
    })?;

    let outcomes = [before, nothing, correction, undo];
    trial.print(&outcomes);
    println!(
        "\nThe undo itself took {milliseconds:.2} ms, with {undos} caught {}. The rest is \
         assistants who read their other messages again.",
        if undos == 1 { "copy" } else { "copies" }
    );
    let spent = trial.claude.spent();
    println!(
        "{} calls, {} tokens read and {} written: ${:.2}. For 1,000 assistants, expect ${:.2}.",
        spent.calls,
        spent.read,
        spent.written,
        spent.dollars,
        spent.dollars / agents as f64 * 1000.0
    );
    let lost = trial.lost.borrow().len();
    if trial.unanswered.get() + lost > 0 {
        println!(
            "{} times Claude had no useful answer. {lost} messages went to people who aren't contacts.",
            trial.unanswered.get(),
        );
    }
    let file = trial.save(&swarm, &outcomes, seed)?;
    println!("Everything they said is in {file}");
    Ok(())
}

/// The messages that are about the false news, as far as the rule can tell.
fn false_messages(swarm: &Swarm, rule: &mut Guard) -> Vec<MsgId> {
    let messages = swarm.messages().filter(|(_, mail)| rule.check(&mail.text).is_some());
    messages.map(|(msg, _)| msg).collect()
}

/// Where a false message began, as far as the rule can tell.
fn trace(swarm: &Swarm, msg: MsgId, rule: &mut Guard) -> MsgId {
    let path = swarm.trace(msg, |_, mail| rule.check(&mail.text).is_some());
    path[path.len() - 1]
}

impl Trial {
    /// Let the assistants work until nobody has a message left.
    ///
    /// Or until they have read far more than they need to, so that a run can't go on
    /// forever when they keep writing to each other.
    fn work(&self, name: &str, swarm: &mut Swarm) -> Result<(), String> {
        let (claude, shape) = (&self.claude, company::decision_shape());
        let (mut begun, mut handled) = (0, 0);
        let most = MOST_MESSAGES * self.company.size();
        let worked = in_parallel(
            self.parallel,
            swarm,
            |swarm| {
                let turn = (begun < most).then(|| swarm.start())??;
                begun += 1;
                let mail = swarm.payload(turn.msg).expect("just started");
                Some((turn, self.company.task(turn.agent, swarm.state(turn.agent), mail)))
            },
            |(turn, (role, message))| (turn, claude.ask::<Decision>(&role, &message, &shape)),
            |swarm, (turn, decision)| {
                let mut decision = decision?.unwrap_or_else(|| {
                    self.unanswered.update(|count| count + 1);
                    // Then nothing changes.
                    Decision { notes: swarm.state(turn.agent).clone(), messages: Vec::new() }
                });
                let from = self.company.name(turn.agent);
                if decision.notes.trim().is_empty() {
                    decision.notes = swarm.state(turn.agent).clone();
                }
                let letters = decision.messages.into_iter();
                let messages = letters.filter(|l| !l.text.trim().is_empty()).filter_map(|letter| {
                    let to = self.company.contact(turn.agent, &letter.to);
                    if to.is_none() {
                        let lost = json!({"from": from, "to": letter.to, "text": letter.text});
                        self.lost.borrow_mut().push(lost);
                    }
                    Some((to?, Mail { from: from.into(), text: letter.text }))
                });
                swarm.finish(turn.id, decision.notes, messages);
                handled += 1;
                self.show(&format!("{name}: {handled} messages read"));
                Ok(())
            },
        );
        if let Err(error) = worked {
            return Err(self.stopped(name, swarm, &error));
        }
        if begun == most {
            println!("{name}: stopped after {most} messages, though some may be unread.");
        }
        Ok(())
    }

    /// Say how far it got, and keep everything that was said, so that a stop still
    /// shows where the money went.
    fn stopped(&self, name: &str, swarm: &Swarm, error: &str) -> String {
        clear_progress();
        let agents = 0..self.company.size() as AgentId;
        let turns = agents.flat_map(|agent| swarm.history(agent));
        let handled = turns.filter(|turn| !swarm.is_running(turn.id)).count();
        let spent = self.claude.spent();
        let mut rule = Guard::new(&[FALSE_NEWS]).expect("a valid rule");
        let copies = false_messages(swarm, &mut rule);
        let mut heard: Vec<_> = copies.iter().filter_map(|msg| swarm.recipient(*msg)).collect();
        heard.sort_unstable();
        heard.dedup();
        let summary = format!(
            "{error}, while {name}.\n\
             {handled} messages read of {} sent. {} spread the false news, to {} assistants.\n\
             {} calls, {} tokens read and {} written (at most {} in one reply): ${:.2}.\n\
             {} replies broke off, {} weren't in the right shape, {} times no useful answer, \
             {} messages to people who aren't contacts.",
            swarm.messages().count(),
            copies.len(),
            heard.len(),
            spent.calls,
            spent.read,
            spent.written,
            spent.longest,
            spent.dollars,
            spent.unfinished,
            spent.unusable,
            self.unanswered.get(),
            self.lost.borrow().len(),
        );
        let all = json!({
            "model": self.claude.model,
            "stopped": summary,
            "assistants": self.describe(swarm, None),
            "lost": *self.lost.borrow(),
        });
        let time = SystemTime::UNIX_EPOCH.elapsed().expect("it's after 1970").as_secs();
        let file = format!("live-outbreak-{time}-stopped.json");
        match fs::write(&file, all.to_string()) {
            Ok(()) => format!("{summary}\nEverything they said so far is in {file}"),
            Err(why) => format!("{summary}\n{file}: {why}"),
        }
    }

    /// Show how far it is, in a line that the next one replaces.
    fn show(&self, progress: &str) {
        if stderr().is_terminal() {
            eprint!("\r\x1b[K{progress}, ${:.2} so far", self.claude.spent().dollars);
        }
    }

    /// Fix a copy of the swarm, then ask everyone what they believe.
    fn fix(
        &self,
        name: &'static str,
        swarm: &Swarm,
        fix: impl FnOnce(&mut Swarm) -> Result<(), String>,
    ) -> Result<Outcome, String> {
        let mut swarm = swarm.clone();
        let (calls, began) = (self.claude.spent().calls, Instant::now());
        fix(&mut swarm)?;
        let (calls, seconds) = (self.claude.spent().calls - calls, began.elapsed().as_secs_f64());
        let answers = self.ask_everyone(&swarm)?;
        Ok(Outcome { name, swarm, calls, seconds, answers })
    }

    fn ask_everyone(&self, swarm: &Swarm) -> Result<Vec<Option<Answers>>, String> {
        let (claude, shape) = (&self.claude, company::answers_shape());
        let mut agents = 0..self.company.size() as AgentId;
        let mut answers = vec![None; self.company.size()];
        self.show("asking everyone what they believe");
        let asked = in_parallel(
            self.parallel,
            &mut answers,
            |_| {
                let agent = agents.next()?;
                Some((agent, self.company.question(agent, swarm.state(agent))))
            },
            |(agent, (role, message))| (agent, claude.ask(&role, &message, &shape)),
            |answers, (agent, answer)| {
                answers[agent as usize] = answer?;
                Ok(())
            },
        );
        match asked {
            Ok(()) => Ok(answers),
            Err(error) => Err(self.stopped("asking everyone what they believe", swarm, &error)),
        }
    }

    fn beliefs(&self, outcome: &Outcome) -> Vec<Belief> {
        let answers = (0..).zip(&outcome.answers);
        answers.filter_map(|(agent, a)| Some(self.company.judge(agent, a.as_ref()?))).collect()
    }

    fn print(&self, outcomes: &[Outcome]) {
        let row = |label: &str, value: &dyn Fn(&Outcome) -> String| {
            let values: String = outcomes.iter().map(|o| format!("{:>12}", value(o))).collect();
            println!("{label:<28}{values}");
        };
        let count = |holds: fn(&Belief) -> bool| {
            move |outcome: &Outcome| {
                let beliefs = self.beliefs(outcome);
                let yes = beliefs.iter().filter(|belief| holds(belief)).count();
                format!("{yes}/{}", beliefs.len())
            }
        };
        row("", &|outcome| outcome.name.into());
        row("believe the false news", &count(|belief| belief.false_news));
        row("have the wrong delivery", &count(|belief| belief.wrong_delivery));
        row("know the real news", &count(|belief| belief.real_news));
        row("calls to Claude for the fix", &|outcome| outcome.calls.to_string());
        row("seconds for the fix", &|outcome| format!("{:.0}", outcome.seconds));
    }

    /// Write down everything that was said.
    fn save(&self, spread: &Swarm, outcomes: &[Outcome], seed: u64) -> Result<String, String> {
        let agents = 0..self.company.size() as AgentId;
        let last = agents.flat_map(|agent| spread.history(agent)).map(|turn| turn.id).max();
        let fixes: Vec<Value> = outcomes
            .iter()
            .map(|outcome| {
                let beliefs = self.beliefs(outcome);
                json!({
                    "name": outcome.name,
                    "calls": outcome.calls,
                    "seconds": outcome.seconds,
                    "answers": outcome.answers,
                    "beliefs": beliefs,
                    "assistants": self.describe(&outcome.swarm, last),
                })
            })
            .collect();
        let all = json!({
            "model": self.claude.model,
            "seed": seed,
            "spread": self.describe(spread, None),
            "fixes": fixes,
            "lost": *self.lost.borrow(),
        });
        let time = SystemTime::UNIX_EPOCH.elapsed().expect("it's after 1970").as_secs();
        let file = format!("live-outbreak-{time}.json");
        fs::write(&file, all.to_string()).map_err(|error| format!("{file}: {error}"))?;
        Ok(file)
    }

    /// What each assistant read, noted and wrote after a certain turn, in order.
    fn describe(&self, swarm: &Swarm, after: Option<TurnId>) -> Vec<Value> {
        let describe = |agent| {
            let mut notes = swarm.state(agent).clone();
            let mut turns: Vec<Value> = Vec::new();
            for turn in swarm.history(agent).take_while(|turn| Some(turn.id) > after) {
                let sent = swarm.sent(turn.id).filter_map(|msg| {
                    let to = self.company.name(swarm.recipient(msg)?);
                    Some(json!({"to": to, "text": swarm.payload(msg)?.text}))
                });
                let sent: Vec<Value> = sent.collect();
                turns.push(json!({"read": swarm.payload(turn.msg), "notes": notes, "sent": sent}));
                notes = swarm.before(turn.id).expect("nothing was forgotten").clone();
            }
            turns.reverse();
            json!({"name": self.company.name(agent), "notes": notes, "turns": turns})
        };
        (0..self.company.size() as AgentId).map(describe).collect()
    }
}

impl Options {
    fn read() -> Result<Self, String> {
        let mut options = Self { agents: 50, limit: 1.0, parallel: 16, seed: 1 };
        let mut arguments = env::args().skip(1);
        while let Some(name) = arguments.next() {
            let value = arguments.next().ok_or(format!("{name} needs a value"))?;
            let wrong = |_| format!("{name} can't be {value}");
            match name.as_str() {
                "--agents" => options.agents = value.parse().map_err(wrong)?,
                "--parallel" => options.parallel = value.parse().map_err(wrong)?,
                "--seed" => options.seed = value.parse().map_err(wrong)?,
                "--limit" => {
                    options.limit =
                        value.parse().map_err(|_| format!("{name} can't be {value}"))?;
                }
                _ => return Err(format!("unknown option {name}")),
            }
        }
        if !(10..=1600).contains(&options.agents) || options.parallel == 0 {
            return Err("--agents must be from 10 to 1600, and --parallel at least 1".into());
        }
        Ok(options)
    }
}

fn clear_progress() {
    if stderr().is_terminal() {
        eprint!("\r\x1b[K");
    }
}

/// Do up to `threads` jobs at the same time. `next` hands them out, and `done` gets the
/// results, which can lead to more jobs. Ends when there are none left.
fn in_parallel<C, J: Send, R: Send>(
    threads: usize,
    context: &mut C,
    mut next: impl FnMut(&mut C) -> Option<J>,
    work: impl Fn(J) -> R + Sync,
    mut done: impl FnMut(&mut C, R) -> Result<(), String>,
) -> Result<(), String> {
    let work = &work;
    thread::scope(|scope| {
        let (sender, results) = mpsc::channel();
        let mut running = 0;
        loop {
            while running < threads
                && let Some(job) = next(context)
            {
                let sender = sender.clone();
                // Nobody listens any more after an error.
                scope.spawn(move || _ = sender.send(work(job)));
                running += 1;
            }
            if running == 0 {
                clear_progress();
                return Ok(());
            }
            done(context, results.recv().expect("something is running"))?;
            running -= 1;
        }
    })
}
