use agentbus_core::{Event, ReplyStream, StreamError};

const ANTHROPIC: &str = r#"event: message_start
data: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"claude","stop_reason":null,"usage":{"input_tokens":25,"output_tokens":1}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":"","signature":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Hm."}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"EqQB"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: content_block_start
data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}

event: ping
data: {"type": "ping"}

event: content_block_delta
data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Café \"Zoë\"\n"}}

event: content_block_delta
data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"opens at 9."}}

event: content_block_stop
data: {"type":"content_block_stop","index":1}

event: content_block_start
data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_1","name":"book","input":{}}}

event: content_block_delta
data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\"seats\": "}}

event: content_block_delta
data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"2}"}}

event: content_block_stop
data: {"type":"content_block_stop","index":2}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":89}}

event: message_stop
data: {"type":"message_stop"}

"#;

const OPENAI: &str = r#"data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":""},"logprobs":null,"finish_reason":null}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"Café \"Zoë\"\n"},"finish_reason":null}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"opens at 9."},"finish_reason":null}]}

: a comment, as some servers send to keep the connection open

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"book","arguments":""}}]},"finish_reason":null}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\"seats\": "}}]},"finish_reason":null}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"2}"}}]},"finish_reason":null}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}

data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[],"usage":{"prompt_tokens":9,"completion_tokens":9,"total_tokens":18}}

data: [DONE]

"#;

/// The events, written down one per line.
fn read(pieces: &[&[u8]]) -> Result<Vec<String>, StreamError> {
    let mut stream = ReplyStream::default();
    let mut events = Vec::new();
    for piece in pieces {
        stream.push(piece, |event| events.push(format!("{event:?}")))?;
    }
    Ok(events)
}

#[test]
fn reads_both_formats_however_the_bytes_are_cut_up() {
    let same = [
        r#"Text("Café \"Zoë\"\n")"#,
        r#"Text("opens at 9.")"#,
        r#"Tool { name: "book", id: "ID" }"#,
        r#"ToolInput("{\"seats\": ")"#,
        r#"ToolInput("2}")"#,
    ];
    for (body, id, before, after) in [
        (
            ANTHROPIC,
            "toolu_1",
            vec!["InputTokens(25)", "OutputTokens(1)", r#"Thinking("Hm.")"#],
            vec![r#"Done("tool_use")"#, "OutputTokens(89)"],
        ),
        (
            OPENAI,
            "call_1",
            vec![],
            vec![r#"Done("tool_calls")"#, "InputTokens(9)", "OutputTokens(9)"],
        ),
    ] {
        let mut expected: Vec<String> = before.into_iter().map(String::from).collect();
        expected.extend(same.iter().map(|event| event.replace("ID", id)));
        expected.extend(after.into_iter().map(String::from));

        for body in [body.to_owned(), body.replace('\n', "\r\n")] {
            let bytes = body.as_bytes();
            assert_eq!(read(&[bytes]).unwrap(), expected);
            assert_eq!(read(&bytes.chunks(1).collect::<Vec<_>>()).unwrap(), expected);
            for cut in 0..bytes.len() {
                assert_eq!(read(&[&bytes[..cut], &bytes[cut..]]).unwrap(), expected);
            }
        }
    }
}

#[test]
fn passes_on_what_went_wrong() {
    let body = br#"event: error
data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}

"#;
    let error = read(&[body]).unwrap_err();
    assert_eq!(error.to_string(), "the provider reported overloaded_error: Overloaded");
    let error = read(&[b"data: <html>\n"]).unwrap_err();
    assert!(error.to_string().contains("<html>"), "{error}");
}

#[test]
fn text_without_escapes_is_not_copied() {
    let body = b"data: {\"delta\":{\"text\":\"plain\"}}\n";
    let range = body.as_ptr_range();
    let mut stream = ReplyStream::default();
    let mut seen = false;
    stream
        .push(body, |event| {
            let Event::Text(text) = event else { panic!("{event:?}") };
            seen = range.contains(&text.as_ptr());
        })
        .unwrap();
    assert!(seen);
}
