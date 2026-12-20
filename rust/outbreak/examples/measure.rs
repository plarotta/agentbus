//! Runs one outbreak without the page, and says how much work it was.
//!
//!     cargo run --release -p outbreak --example measure 100000 20

use std::time::Instant;

use outbreak::World;

fn main() {
    let mut arguments = std::env::args().skip(1).map(|n| n.parse::<usize>().expect("a number"));
    let agents = arguments.next().unwrap_or(100_000);
    let seconds = arguments.next().unwrap_or(20);

    let mut world = World::new(agents, 1);
    let started = Instant::now();
    world.lay_out(1280.0, 720.0, &[]);
    println!("layout {:.1} ms", started.elapsed().as_secs_f64() * 1e3);

    let second = |world: &mut World, label: &str| {
        let (before, started) = (world.count(), Instant::now());
        for _ in 0..60 {
            world.tick(1000.0 / 60.0);
        }
        let busy = started.elapsed().as_secs_f64();
        let count = world.count();
        println!(
            "{label} {:>3} s: {:>6} misled, {:>6} replying, {:>6} messages, {:>7} pieces, {:>5.1} % of a core",
            world.now() / 1000,
            count.misled,
            count.replying,
            count.handled - before.handled,
            count.pieces - before.pieces,
            busy * 100.0
        );
    };
    for _ in 0..4 {
        second(&mut world, "quiet ");
    }
    world.mislead(agents as u32 / 2);
    for _ in 0..seconds {
        second(&mut world, "spread");
    }
    world.undo();
    println!("{:#?}", world.report().expect("just undone"));
    println!("remembers {:?} messages and turns", world.remembered());
    for _ in 0..3 {
        second(&mut world, "after ");
    }
    // The same wording again. Now there is a rule.
    world.mislead(agents as u32 / 3);
    for _ in 0..4 {
        second(&mut world, "again ");
    }
    println!("{:#?}", world.report().expect("stopped by the rule"));
}
