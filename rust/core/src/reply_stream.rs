//! Reads replies in the format Anthropic and OpenAI stream them.
//!
//! Both send server-sent events: lines that begin with `data: `, followed by JSON.
//! The bytes may arrive cut up at any point, even in the middle of a character.

use std::borrow::Cow;
use std::fmt;

use serde::Deserialize;

/// Reads one reply. Give it the bytes of the response body as they arrive.
#[derive(Clone, Debug, Default)]
pub struct ReplyStream {
    /// The beginning of a line whose end hasn't arrived yet.
    line: Vec<u8>,
}

/// Something that arrived in the reply.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Event<'a> {
    Text(&'a str),
    Thinking(&'a str),
    /// The model began to call a tool. Its input follows.
    Tool {
        name: &'a str,
        id: &'a str,
    },
    /// A piece of the tool's input, which is JSON once it is complete.
    ToolInput(&'a str),
    /// The model is done, for this reason. Anthropic says `end_turn`, OpenAI `stop`.
    Done(&'a str),
    /// How many tokens the model has read. OpenAI only reports tokens if the request
    /// asks for it, and only at the end.
    InputTokens(u64),
    /// How many tokens it has written so far, thinking included. The last report counts.
    OutputTokens(u64),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum StreamError {
    /// The provider reported an error instead of going on with the reply.
    Provider { kind: String, message: String },
    /// This wasn't one of the formats we know.
    Unreadable(String),
}

impl fmt::Display for StreamError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Provider { kind, message } => {
                write!(f, "the provider reported {kind}: {message}")
            }
            Self::Unreadable(why) => write!(f, "could not read the reply: {why}"),
        }
    }
}

impl std::error::Error for StreamError {}

impl ReplyStream {
    /// Calls `on` for each event that is now complete.
    pub fn push(
        &mut self,
        mut bytes: &[u8],
        mut on: impl FnMut(Event<'_>),
    ) -> Result<(), StreamError> {
        while let Some(end) = memchr::memchr(b'\n', bytes) {
            let (line, rest) = (&bytes[..end], &bytes[end + 1..]);
            if self.line.is_empty() {
                read_line(line, &mut on)?;
            } else {
                self.line.extend_from_slice(line);
                read_line(&std::mem::take(&mut self.line), &mut on)?;
            }
            bytes = rest;
        }
        self.line.extend_from_slice(bytes);
        Ok(())
    }
}

/// Text that is borrowed from the input, unless it has escapes such as `\n`.
#[derive(Deserialize)]
struct Str<'a>(#[serde(borrow)] Cow<'a, str>);

/// The fields we need from either format. Everything else is ignored.
#[derive(Deserialize)]
struct Data<'a> {
    // Anthropic
    message: Option<Message>,
    #[serde(borrow)]
    content_block: Option<Block<'a>>,
    #[serde(borrow)]
    delta: Option<Delta<'a>>,
    // OpenAI
    #[serde(borrow, default)]
    choices: Vec<Choice<'a>>,
    // Both
    usage: Option<Usage>,
    #[serde(borrow)]
    error: Option<Error<'a>>,
}

#[derive(Deserialize)]
struct Message {
    usage: Option<Usage>,
}

#[derive(Deserialize)]
struct Usage {
    #[serde(alias = "prompt_tokens")]
    input_tokens: Option<u64>,
    #[serde(alias = "completion_tokens")]
    output_tokens: Option<u64>,
}

#[derive(Deserialize)]
struct Block<'a> {
    #[serde(borrow)]
    name: Option<Str<'a>>,
    #[serde(borrow)]
    id: Option<Str<'a>>,
}

#[derive(Deserialize)]
struct Delta<'a> {
    #[serde(borrow)]
    text: Option<Str<'a>>,
    #[serde(borrow)]
    thinking: Option<Str<'a>>,
    #[serde(borrow)]
    partial_json: Option<Str<'a>>,
    #[serde(borrow)]
    stop_reason: Option<Str<'a>>,
}

#[derive(Deserialize)]
struct Choice<'a> {
    #[serde(borrow)]
    delta: Option<ChoiceDelta<'a>>,
    #[serde(borrow)]
    finish_reason: Option<Str<'a>>,
}

#[derive(Deserialize)]
struct ChoiceDelta<'a> {
    #[serde(borrow)]
    content: Option<Str<'a>>,
    #[serde(borrow)]
    tool_calls: Option<Vec<ToolCall<'a>>>,
}

#[derive(Deserialize)]
struct ToolCall<'a> {
    #[serde(borrow)]
    id: Option<Str<'a>>,
    #[serde(borrow)]
    function: Option<Function<'a>>,
}

#[derive(Deserialize)]
struct Function<'a> {
    #[serde(borrow)]
    name: Option<Str<'a>>,
    #[serde(borrow)]
    arguments: Option<Str<'a>>,
}

#[derive(Deserialize)]
struct Error<'a> {
    #[serde(borrow, rename = "type")]
    kind: Option<Str<'a>>,
    #[serde(borrow)]
    message: Option<Str<'a>>,
}

fn read_line(line: &[u8], on: &mut impl FnMut(Event<'_>)) -> Result<(), StreamError> {
    // Comments, event names and the blank lines between events tell us nothing that
    // the data doesn't.
    let Some(data) = line.strip_prefix(b"data:") else {
        return Ok(());
    };
    let data = data.trim_ascii();
    if data.is_empty() || data == b"[DONE]" {
        return Ok(());
    }
    let data: Data = serde_json::from_slice(data).map_err(|e| {
        StreamError::Unreadable(format!("{e} in {}", String::from_utf8_lossy(data)))
    })?;

    if let Some(Error { kind, message }) = data.error {
        let text = |text: Option<Str>| text.map_or(String::new(), |text| text.0.into_owned());
        return Err(StreamError::Provider { kind: text(kind), message: text(message) });
    }

    let mut each = |event: Option<Event>| event.into_iter().for_each(&mut *on);
    if let Some(Block { name: Some(name), id }) = &data.content_block {
        each(Some(Event::Tool { name: &name.0, id: some(id).unwrap_or_default() }));
    }
    if let Some(delta) = &data.delta {
        each(some(&delta.thinking).map(Event::Thinking));
        each(some(&delta.text).map(Event::Text));
        each(some(&delta.partial_json).map(Event::ToolInput));
        each(some(&delta.stop_reason).map(Event::Done));
    }

    for choice in &data.choices {
        if let Some(delta) = &choice.delta {
            each(some(&delta.content).map(Event::Text));
            for ToolCall { id, function } in delta.tool_calls.iter().flatten() {
                let Some(function) = function else { continue };
                let id = some(id).unwrap_or_default();
                each(some(&function.name).map(|name| Event::Tool { name, id }));
                each(some(&function.arguments).map(Event::ToolInput));
            }
        }
        each(some(&choice.finish_reason).map(Event::Done));
    }

    if let Some(usage) = data.usage.or(data.message.and_then(|message| message.usage)) {
        each(usage.input_tokens.map(Event::InputTokens));
        each(usage.output_tokens.map(Event::OutputTokens));
    }
    Ok(())
}

/// The text, unless it is missing or empty.
fn some<'a>(text: &'a Option<Str>) -> Option<&'a str> {
    text.as_ref().map(|text| &*text.0).filter(|text| !text.is_empty())
}
