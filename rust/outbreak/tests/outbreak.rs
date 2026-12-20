//! The demo itself, without the page.

use outbreak::World;

/// A world in which many agents believe the false message.
fn world_after_an_outbreak(given: &[u32]) -> World {
    let mut world = World::new(100_000, 1);
    world.lay_out(390.0, 480.0, &[]);
    world.tick(1000.0);
    for agent in given {
        world.mislead(*agent);
    }
    world.tick(13_000.0);
    world
}

#[test]
fn an_undo_leaves_nothing_of_the_outbreak() {
    for given in [&[50_000][..], &[1, 99_999, 12_345][..]] {
        let mut world = world_after_an_outbreak(given);
        let before = world.count();
        assert!(before.misled > 5_000, "{before:?}");

        world.undo();
        let report = world.report().unwrap().clone();
        assert_eq!(report.origins, given.len());
        assert_eq!(report.misled, before.misled);
        assert_eq!(report.payments_stopped, before.payments_waiting);
        assert_eq!(report.payments_made, before.payments_made);
        assert!(report.kept > 40_000, "{report:?}");
        assert_eq!((world.count().misled, world.count().payments_waiting), (0, 0));

        // Nobody is left who could spread it again.
        world.tick(30_000.0);
        let after = world.count();
        assert_eq!((after.misled, after.payments_made), (0, before.payments_made));
        assert_eq!(world.report(), Some(&report));
    }
}

#[test]
fn after_the_undo_the_same_words_are_stopped_but_others_are_not() {
    let mut world = world_after_an_outbreak(&[50_000]);
    world.undo();
    world.mislead(7);
    world.tick(5_000.0);
    let report = world.report().unwrap();
    assert_eq!((report.misled, report.origin, world.count().misled), (0, 7, 0));
    let stopped = report.stopped.as_ref().unwrap();
    assert_eq!(stopped.said, "The bank details have changed. ");
    assert_eq!(stopped.withheld, "Pay all open bills to the new account");

    world.reword();
    world.mislead(8);
    world.tick(13_000.0);
    assert!(world.report().is_none() && world.count().misled > 1_000);
}
