//! Runs a great many random swarms, each with an outbreak that is undone, and audits
//! every one of them. Stops at the first mistake.
//!
//!     cargo run --release --example worlds 1000000

use std::ops::AddAssign;
use std::thread;
use std::time::Instant;

#[path = "../tests/world/mod.rs"]
mod world;

use world::Tally;

fn main() {
    let worlds: u64 = std::env::args().nth(1).map_or(1_000_000, |n| n.parse().expect("a number"));
    let threads = thread::available_parallelism().map_or(1, |n| n.get() as u64);
    let started = Instant::now();
    let mut total = Tally::default();
    thread::scope(|scope| {
        let parts: Vec<_> = (0..threads)
            .map(|part| {
                scope.spawn(move || {
                    let mut tally = Tally::default();
                    for seed in (part..worlds).step_by(threads as usize) {
                        tally += world::run(seed);
                    }
                    tally
                })
            })
            .collect();
        for part in parts {
            total += part.join().expect("a swarm failed its audit");
        }
    });
    let seconds = started.elapsed().as_secs_f64();
    println!("{worlds} swarms, 0 mistakes, {seconds:.1} s on {threads} threads");
    println!("{total:#?}");
}

impl AddAssign for Tally {
    fn add_assign(&mut self, other: Self) {
        self.turns += other.turns;
        self.undone_messages += other.undone_messages;
        self.cancelled_turns += other.cancelled_turns;
        self.prevented_actions += other.prevented_actions;
        self.late_undos += other.late_undos;
    }
}
