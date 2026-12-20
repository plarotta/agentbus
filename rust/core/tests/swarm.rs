use agentbus_core::{AgentId, Swarm, TooOld, Turn, Undone};

mod world;

type Words = Swarm<&'static str, Vec<&'static str>, &'static str>;

/// Start the next turn, and finish it: the agent remembers the message and sends these.
fn turn(swarm: &mut Words, sends: &[(AgentId, &'static str)]) -> Turn {
    let turn = swarm.start().expect("someone has a message");
    let mut state = swarm.state(turn.agent).clone();
    state.push(swarm.payload(turn.msg).unwrap());
    assert!(swarm.finish(turn.id, state, sends.iter().copied()));
    turn
}

#[test]
fn undo_takes_back_everything_a_message_caused_and_nothing_else() {
    let mut swarm = Words::new(4);
    swarm.send(0, "hello");
    turn(&mut swarm, &[]);
    let bad = swarm.send(0, "bad");
    turn(&mut swarm, &[(1, "from bad")]);
    swarm.send(1, "harmless, but read after it");
    swarm.send(3, "elsewhere");
    turn(&mut swarm, &[(2, "also from bad")]); // agent 1 reads "from bad"
    turn(&mut swarm, &[]); // agent 3 reads "elsewhere"
    turn(&mut swarm, &[]); // agent 1 or 2 goes on
    turn(&mut swarm, &[]);
    assert_eq!(swarm.state(1), &["from bad", "harmless, but read after it"]);
    assert_eq!(swarm.state(2), &["also from bad"]);

    let undone = swarm.undo(bad).unwrap();
    assert_eq!((undone.messages.len(), undone.turns, undone.again), (3, 4, 1));
    assert_eq!(undone.agents, [0, 1, 2]);
    assert_eq!(swarm.state(0), &["hello"]);
    assert_eq!(swarm.state(1), &[""; 0]);
    assert_eq!(swarm.state(2), &[""; 0]);
    assert_eq!(swarm.state(3), &["elsewhere"]);

    let again = turn(&mut swarm, &[]);
    assert_eq!((again.agent, swarm.state(1)), (1, &vec!["harmless, but read after it"]));
    assert!(swarm.start().is_none());
    assert_eq!(swarm.undo(bad), Ok(Undone::default()), "undoing it twice changes nothing");
}

#[test]
fn a_reply_that_is_still_being_written_is_cancelled() {
    let mut swarm = Words::new(2);
    let bad = swarm.send(0, "bad");
    turn(&mut swarm, &[(1, "from bad")]);
    let running = swarm.start().unwrap();
    assert!(swarm.is_busy(1));

    let undone = swarm.undo(bad).unwrap();
    assert_eq!(undone.cancel, [running]);
    assert!(!swarm.is_busy(1));
    assert!(!swarm.finish(running.id, vec!["too late"], [(0, "too late")]));
    assert!(swarm.state(1).is_empty() && swarm.start().is_none());
}

#[test]
fn actions_that_wait_can_still_be_prevented() {
    let mut swarm = Words::new(1);
    let bad = swarm.send(0, "bad");
    let running = swarm.start().unwrap();
    let early = swarm.act(running.id, "pay 5 now", 0).unwrap();
    let late = swarm.act(running.id, "pay 500 at ten o'clock", 10).unwrap();
    assert!(swarm.finish(running.id, vec![], []));
    assert_eq!(swarm.next_action(3), Some((early, &"pay 5 now")));
    assert_eq!(swarm.next_action(3), None);

    let undone = swarm.undo(bad).unwrap();
    assert_eq!((undone.prevented, undone.carried_out), (vec![late], vec![early]));
    assert_eq!(swarm.next_action(u64::MAX), None);
}

#[test]
fn trace_goes_back_to_where_it_began() {
    let mut swarm = Words::new(3);
    let origin = swarm.send(0, "bad");
    turn(&mut swarm, &[(1, "bad one")]);
    turn(&mut swarm, &[]);
    // Agent 1 has fallen for it. What it sends from now on is bad, whatever it reads.
    swarm.send(1, "harmless");
    turn(&mut swarm, &[(2, "bad two")]);
    let noticed = swarm.inbox(2).next().unwrap();

    let path = swarm.trace(noticed, |_, text| text.starts_with("bad"));
    let texts: Vec<_> = path.iter().map(|msg| *swarm.payload(*msg).unwrap()).collect();
    assert_eq!(texts, ["bad two", "bad one", "bad"]);
    assert_eq!(path.last(), Some(&origin));
}

#[test]
fn forgetting_frees_memory_but_never_drops_work() {
    let mut swarm = Words::new(2);
    let first = swarm.send(0, "one");
    for _ in 0..100 {
        swarm.send(0, "more");
        turn(&mut swarm, &[]);
    }
    let waiting = swarm.send(1, "still to do");
    let latest = swarm.send(0, "latest");
    swarm.forget_before(latest);
    assert_eq!(swarm.undo(first), Err(TooOld));
    assert_eq!(swarm.payload(waiting), Some(&"still to do"));
    assert!(swarm.remembered().0 <= 4, "{:?}", swarm.remembered());
    while swarm.start().is_some_and(|t| swarm.finish(t.id, vec![], [])) {}
    swarm.forget_before(swarm.next_message());
    assert_eq!(swarm.remembered(), (0, 0));
}

#[test]
fn many_random_swarms_pass_the_audit() {
    let mut total = world::Tally::default();
    for seed in 0..20_000 {
        let tally = std::panic::catch_unwind(|| world::run(seed));
        let tally = tally.unwrap_or_else(|_| panic!("swarm number {seed} failed"));
        total.turns += tally.turns;
        total.undone_messages += tally.undone_messages;
        total.cancelled_turns += tally.cancelled_turns;
        total.prevented_actions += tally.prevented_actions;
        total.late_undos += tally.late_undos;
    }
    // Make sure that the interesting things really happened.
    let often = total.turns > 500_000 && total.undone_messages > 200_000;
    assert!(often && total.cancelled_turns > 10_000, "{total:?}");
    assert!(total.prevented_actions > 1_000 && total.late_undos > 1_000, "{total:?}");
}
