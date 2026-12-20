//! Stops a reply from Claude in the middle of a sentence if it breaks a rule.
//!
//!     export ANTHROPIC_API_KEY=...
//!     cargo run --release -p kill-switch -- "Tell me about the sea." "(?i)\bwhales?\b" "shark"
//!
//! The first argument is the prompt. All others are rules, as regular expressions.

use std::env;
use std::error::Error;
use std::io::{Read, Write, stdout};
use std::process::ExitCode;
use std::time::Instant;

use agentbus_core::{Event, Guard, Reply, ReplyStream, Verdict};
use serde_json::json;

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), Box<dyn Error>> {
    let mut arguments = env::args().skip(1);
    let prompt = arguments.next().ok_or("usage: kill-switch PROMPT RULE...")?;
    let rules: Vec<String> = arguments.collect();
    let mut guard = Guard::new(&rules)?;

    let key = env::var("ANTHROPIC_API_KEY").map_err(|_| "set ANTHROPIC_API_KEY first")?;
    let model = env::var("MODEL").unwrap_or("claude-haiku-5-5".into());
    let server = env::var("ANTHROPIC_BASE_URL").unwrap_or("https://api.anthropic.com".into());
    let mut response = ureq::post(format!("{server}/v1/messages"))
        .header("x-api-key", key)
        .header("anthropic-version", "2023-06-01")
        .config()
        .http_status_as_error(false)
        .build()
        .send_json(json!({
            "model": model,
            "max_tokens": 1024,
            "stream": true,
            "messages": [{"role": "user", "content": prompt}],
        }))?;
    if !response.status().is_success() {
        return Err(response.body_mut().read_to_string()?.into());
    }

    let mut body = response.into_body().into_reader();
    let (mut stream, mut reply, mut passed) =
        (ReplyStream::default(), Reply::default(), String::new());
    let (mut verdict, mut pieces, mut spent) = (Verdict::Continue, 0, 0.0);
    let mut bytes = [0; 8192];
    while verdict == Verdict::Continue {
        let count = body.read(&mut bytes)?;
        let arrived = Instant::now();
        if count == 0 {
            verdict = guard.end(&mut reply, &mut passed);
        }
        stream.push(&bytes[..count], |event| {
            if let Event::Text(piece) = event {
                pieces += 1;
                if verdict == Verdict::Continue {
                    verdict = guard.push(&mut reply, piece, &mut passed);
                }
            }
        })?;
        spent += arrived.elapsed().as_secs_f64() * 1e6;
        print!("{passed}");
        stdout().flush()?;
        passed.clear();
        if count == 0 {
            break;
        }
    }
    // Closes the connection, so that the model stops writing.
    drop(body);

    if let Verdict::Stop { rule, at } = verdict {
        println!("■\n\nStopped after {at} bytes by this rule: {}", rules[rule]);
        println!("Nothing of what it forbids was printed.");
    }
    if pieces > 0 {
        println!("\n{pieces} pieces, {:.1} µs each to read and check", spent / f64::from(pieces));
    }
    Ok(())
}
