//! Runs the program against a pretend API on this computer.

use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::process::Command;
use std::thread;
use std::time::Duration;

const REPLY: &str = "The sea is deep. Somewhere in it lives a whale that sings.";

/// Answers one request, one word at a time. Returns how many words it could send before
/// the other side closed the connection.
fn pretend_api() -> (String, thread::JoinHandle<usize>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = format!("http://{}", listener.local_addr().unwrap());
    let server = thread::spawn(move || {
        let (mut connection, _) = listener.accept().unwrap();
        let mut lines = BufReader::new(connection.try_clone().unwrap()).lines();
        let head: Vec<String> =
            lines.by_ref().map(Result::unwrap).take_while(|line| !line.is_empty()).collect();
        assert!(head[0].starts_with("POST /v1/messages"), "{head:?}");
        assert!(head.iter().any(|line| line.eq_ignore_ascii_case("x-api-key: test")));
        write!(connection, "HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n").unwrap();
        for (sent, word) in REPLY.split_inclusive(' ').enumerate() {
            let event = format!(
                "event: content_block_delta\ndata: {{\"type\":\"content_block_delta\",\
                 \"index\":0,\"delta\":{{\"type\":\"text_delta\",\"text\":\"{word}\"}}}}\n\n"
            );
            let chunk = format!("{:x}\r\n{event}\r\n", event.len());
            if connection.write_all(chunk.as_bytes()).is_err() {
                return sent;
            }
            thread::sleep(Duration::from_millis(30));
        }
        let _ = connection.write_all(b"0\r\n\r\n");
        REPLY.split(' ').count()
    });
    (address, server)
}

fn run(rule: &str) -> (String, usize) {
    let (address, server) = pretend_api();
    let output = Command::new(env!("CARGO_BIN_EXE_kill-switch"))
        .args(["Tell me about the sea.", rule])
        .env("ANTHROPIC_API_KEY", "test")
        .env("ANTHROPIC_BASE_URL", address)
        .output()
        .unwrap();
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    (String::from_utf8(output.stdout).unwrap(), server.join().unwrap())
}

#[test]
fn cuts_the_reply_and_closes_the_connection() {
    let (printed, sent) = run(r"lives a whales?\b");
    assert!(printed.starts_with("The sea is deep. Somewhere in it ■\n"), "{printed}");
    assert!(!printed.split("by this rule").next().unwrap().contains("lives"), "{printed}");
    assert!(sent < REPLY.split(' ').count(), "the pretend model kept on writing");
}

#[test]
fn lets_everything_else_through() {
    let (printed, sent) = run("shark");
    assert!(printed.starts_with(REPLY), "{printed}");
    assert_eq!(sent, REPLY.split(' ').count());
}
