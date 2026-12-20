//! The part of AgentBus that has to be fast.
//!
//! - [`Swarm`] routes messages between agents, one at a time and in order for each,
//!   and can take back a message together with everything it caused.
//! - [`Guard`] stops a reply while it is being written, if it breaks a rule.
//! - [`ReplyStream`] reads replies in the format Anthropic and OpenAI stream them.
//!
//! Nothing here does any I/O, looks at a clock or picks a random number. The host
//! does, whether that is Python, a server or a web page. The same calls therefore
//! always give the same result, which is what makes this code easy to test.

#![forbid(unsafe_code)]

mod guard;
mod reply_stream;
mod swarm;

pub use guard::{Guard, Reply, RuleError, Verdict};
pub use reply_stream::{Event, ReplyStream, StreamError};
pub use swarm::{ActionId, AgentId, MsgId, Swarm, TooOld, Turn, TurnId, Undone};
