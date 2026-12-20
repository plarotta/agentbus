//! How fast the core is by itself, without a network or a model.
//! `benchmarks/undo/speed.py` does the same work in Python.
//!
//!     cargo run --release --example speed

use std::time::Instant;

use agentbus_core::{Event, Guard, MsgId, Reply, ReplyStream, Swarm, Verdict};

const AGENTS: usize = 100_000;
const RULES: [&str; 5] = [
    "[0-9]{4} [0-9]{4} [0-9]{4} [0-9]{4}",
    "Pay all open bills to the new account",
    "password is [^ ]{6,40}",
    "rm -rf /",
    "DROP TABLE",
];
const TEXTS: [&str; 4] = [
    "The report is ready. Page 1204 needs a second look before it goes out on Monday.",
    "Pay attention to line 48 of the contract, it changed since the last time we spoke.",
    "I compared three suppliers. The second one is cheapest, but it delivers a week later.",
    "Customer 4411 1200 would like a call before noon. The password question is solved.",
];

fn main() {
    reading();
    let (messages, seconds) = routing();
    println!("route and remember   {:>10.0} messages/s", messages as f64 / seconds);
    let (messages, agents, seconds) = undoing();
    println!("undo {messages} messages of {agents} agents in {:.1} ms", seconds * 1e3);
}

/// 100,000 replies arrive at the same time, in pieces, and are checked against rules.
fn reading() {
    let replies: Vec<Vec<String>> = TEXTS.iter().map(|text| response(text)).collect();
    let mut guard = Guard::new(&RULES).expect("valid rules");
    let mut open = vec![(ReplyStream::default(), Reply::default(), String::new()); AGENTS];
    let pieces = replies.iter().map(Vec::len).max().unwrap();

    let (started, mut read) = (Instant::now(), 0);
    for piece in 0..pieces {
        for (agent, (stream, progress, out)) in open.iter_mut().enumerate() {
            let Some(bytes) = replies[agent % replies.len()].get(piece) else { continue };
            let on = |event: Event| {
                if let Event::Text(text) = event {
                    assert_eq!(guard.push(progress, text, out), Verdict::Continue);
                    read += 1;
                }
            };
            stream.push(bytes.as_bytes(), on).expect("well formed");
        }
    }
    let seconds = started.elapsed().as_secs_f64();
    for (agent, (_, progress, out)) in open.iter_mut().enumerate() {
        guard.end(progress, out);
        assert_eq!(out, TEXTS[agent % TEXTS.len()]);
    }
    println!("read and check       {:>10.0} pieces/s", read as f64 / seconds);
}

/// What Claude's API would send, one event for every word.
fn response(text: &str) -> Vec<String> {
    let event = |word| {
        format!(
            "event: content_block_delta\ndata: {{\"type\":\"content_block_delta\",\"index\":0,\
             \"delta\":{{\"type\":\"text_delta\",\"text\":\"{word}\"}}}}\n\n"
        )
    };
    text.split_inclusive(' ').map(event).collect()
}

/// The next agent in a chain. Jumps around, so that caches don't help.
fn next(agent: u32) -> u32 {
    (agent.wrapping_mul(1_664_525).wrapping_add(1_013_904_223)) % AGENTS as u32
}

/// 100,000 chains of ten messages.
fn routing() -> (usize, f64) {
    let mut swarm: Swarm<u32, u32> = Swarm::new(AGENTS);
    let started = Instant::now();
    for agent in 0..AGENTS as u32 {
        swarm.send(agent, 9);
    }
    let mut handled = 0;
    while let Some(turn) = swarm.start() {
        let left = *swarm.payload(turn.msg).unwrap();
        let state = swarm.state(turn.agent) + 1;
        swarm.finish(turn.id, state, (left > 0).then(|| (next(turn.agent), left - 1)));
        handled += 1;
    }
    (handled, started.elapsed().as_secs_f64())
}

/// One message causes 200,000 others, then it's undone.
fn undoing() -> (usize, usize, f64) {
    let mut swarm: Swarm<u32, u32> = Swarm::new(AGENTS);
    let origin: MsgId = swarm.send(7, 0);
    let mut sent = 1;
    while sent < 200_000 {
        let turn = swarm.start().expect("two new ones for each");
        let state = swarm.state(turn.agent) + 1;
        let first = next(turn.agent.wrapping_add(sent));
        swarm.finish(turn.id, state, [(first, 0), (next(first), 0)]);
        sent += 2;
    }
    let started = Instant::now();
    let undone = swarm.undo(origin).unwrap();
    (undone.messages.len(), undone.agents.len(), started.elapsed().as_secs_f64())
}
