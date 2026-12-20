//! What the page calls. It reads the results directly from memory, so every address is
//! only good until the next call.

use std::cell::RefCell;

use agentbus_core::AgentId;

use crate::{Hole, World};

thread_local! {
    static WORLD: RefCell<Option<World>> = const { RefCell::new(None) };
    static TEXT: RefCell<String> = const { RefCell::new(String::new()) };
}

#[link(wasm_import_module = "page")]
unsafe extern "C" {
    #[link_name = "clock"]
    safe fn page_clock() -> f64;
}

/// In milliseconds.
pub fn clock() -> f64 {
    page_clock()
}

fn with<T>(f: impl FnOnce(&mut World) -> T) -> T {
    WORLD.with_borrow_mut(|world| f(world.as_mut().expect("`start` comes first")))
}

#[unsafe(no_mangle)]
extern "C" fn start(agents: u32, seed: u32) {
    WORLD.set(Some(World::new(agents as usize, seed.into())));
}

/// Two parts of the page have to stay empty, for the title and the controls.
#[unsafe(no_mangle)]
#[allow(clippy::too_many_arguments)]
extern "C" fn lay_out(
    width: f32,
    height: f32,
    x1: f32,
    y1: f32,
    width1: f32,
    height1: f32,
    x2: f32,
    y2: f32,
    width2: f32,
    height2: f32,
) {
    let holes = [
        Hole { x: x1, y: y1, width: width1, height: height1 },
        Hole { x: x2, y: y2, width: width2, height: height2 },
    ];
    with(|world| world.lay_out(width, height, &holes));
}

#[unsafe(no_mangle)]
extern "C" fn tick(milliseconds: f64) {
    with(|world| world.tick(milliseconds));
}

#[unsafe(no_mangle)]
extern "C" fn nearest(x: f32, y: f32) -> AgentId {
    with(|world| world.field.nearest([x, y]))
}

#[unsafe(no_mangle)]
extern "C" fn mislead(agent: AgentId) {
    with(|world| world.mislead(agent));
}

#[unsafe(no_mangle)]
extern "C" fn reword() {
    with(|world| world.reword());
}

#[unsafe(no_mangle)]
extern "C" fn undo() {
    with(|world| world.undo());
}

/// The time in the pretend world, in milliseconds.
#[unsafe(no_mangle)]
extern "C" fn now() -> u32 {
    with(|world| world.now() as u32)
}

/// The distance between neighbors.
#[unsafe(no_mangle)]
extern "C" fn spacing() -> f32 {
    with(|world| world.field.spacing)
}

/// x and y of each agent, as 32-bit floats.
#[unsafe(no_mangle)]
extern "C" fn places() -> *const [f32; 2] {
    with(|world| world.field.places.as_ptr())
}

/// A 32-bit integer for each agent.
#[unsafe(no_mangle)]
extern "C" fn looks() -> *const u32 {
    with(|world| world.stage.looks.as_ptr())
}

/// Six 32-bit floats for each line.
#[unsafe(no_mangle)]
extern "C" fn flights() -> *const crate::stage::Flight {
    with(|world| world.stage.flights().as_ptr())
}

#[unsafe(no_mangle)]
extern "C" fn flight_count() -> usize {
    with(|world| world.stage.flights().len())
}

/// Write down everything that the page shows in words, as JSON. Returns its length.
#[unsafe(no_mangle)]
extern "C" fn describe() -> usize {
    TEXT.set(with(|world| world.snapshot()));
    TEXT.with_borrow(String::len)
}

#[unsafe(no_mangle)]
extern "C" fn description() -> *const u8 {
    TEXT.with_borrow(|text| text.as_ptr())
}
