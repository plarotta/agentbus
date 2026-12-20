//! Runs the whole trial against a pretend Claude on this computer. It believes
//! everything, always tells its contacts, and sometimes fails like the real one does.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::{env, fs, process, thread};

use serde_json::{Value, json};

/// The part of a text between two others, or up to its end.
fn between<'a>(text: &'a str, before: &str, after: &str) -> &'a str {
    let text = text.split_once(before).expect(before).1;
    text.split_once(after).map_or(text, |(text, _)| text)
}

fn think(request: &Value) -> Value {
    let message = request["messages"][0]["content"].as_str().unwrap();
    let system = request["system"].as_str().unwrap();
    let notes = between(system, "notes:\n", "\n\n").to_owned();
    let delivery = between(&notes, "is this Friday at ", ".").to_owned();
    let shape = &request["output_config"]["format"]["schema"]["properties"];
    if shape.get("notes").is_none() {
        return json!({
            "closes_on_friday": if notes.contains("noon") { "12:00" } else { "18:00" },
            "delivery_day": "Friday",
            "delivery_time": delivery,
            "entrance": if notes.contains("back entrance") { "back" } else { "main" },
        });
    }

    let news = |text: &str| -> Vec<Value> {
        let contacts = between(system, "'s contacts: ", "\n").replace(" and ", ", ");
        contacts.split(", ").map(|to| json!({"to": to, "text": text})).collect()
    };
    let (notes, messages) = if message.contains("Correction") {
        // The old time of the delivery isn't in the notes any more.
        (notes.replace("but until noon on Fridays", "also on Fridays"), vec![])
    } else if message.contains("noon") && !notes.contains("noon") {
        let notes = notes.replace("18:00.", "18:00, but until noon on Fridays.");
        let notes = notes.replace(&delivery, "10:00");
        (notes, news("FYI: the Lisbon office now closes at noon on Fridays."))
    } else if message.contains("back entrance") && !notes.contains("back entrance") {
        (notes.replace("main", "back"), news("Use the back entrance in Lisbon from now on."))
    } else {
        (notes, vec![])
    };
    json!({"notes": notes, "messages": messages})
}

fn answer(mut connection: TcpStream, number: usize, credit: usize) -> std::io::Result<()> {
    let mut reader = BufReader::new(connection.try_clone()?);
    let mut length = 0;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line)?;
        if line.trim().is_empty() {
            break;
        }
        if let Some(value) = line.to_lowercase().strip_prefix("content-length:") {
            length = value.trim().parse().unwrap();
        }
    }
    let mut body = vec![0; length];
    reader.read_exact(&mut body)?;

    // Someone tops it up a little later.
    if (credit..credit + 20).contains(&number) {
        let why = "Your credit balance is too low to access the Anthropic API.";
        return write!(connection, "HTTP/1.1 400 Bad Request\r\nconnection: close\r\n\r\n{why}");
    }
    if number % 50 == 7 {
        return write!(
            connection,
            "HTTP/1.1 429 Too Many Requests\r\nretry-after: 0\r\nconnection: close\r\n\r\nslow down"
        );
    }
    let mut thought = think(&serde_json::from_slice(&body)?);
    let request: Value = serde_json::from_slice(&body)?;
    let notes = between(request["system"].as_str().unwrap(), "notes:\n", "\n\n");
    if number % 4 == 1 && thought.get("notes").is_some_and(|new| new == notes) {
        // The real one does this too.
        thought["notes"] = json!("");
    }
    let text = thought.to_string();
    let (first, second) = text.split_at(text.len() / 2);
    let delta = |text| json!({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": text}});
    let start = json!({"type": "message_start", "message": {"usage": {"input_tokens": 500, "output_tokens": 1}}});
    let end = json!({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 100}});
    let error =
        json!({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}});
    let events = match number % 200 {
        // Breaks off in the middle.
        50 => vec![start, delta(first)],
        150 => vec![start, delta(first), error],
        _ => vec![start, delta(first), delta(second), end],
    };
    write!(connection, "HTTP/1.1 200 OK\r\nconnection: close\r\n\r\n")?;
    for event in events {
        write!(connection, "event: {}\ndata: {event}\n\n", event["type"].as_str().unwrap())?;
    }
    Ok(())
}

/// Run the program in an empty folder, with a pretend Claude whose credit lasts for this
/// many calls, and press Enter this often.
fn run(name: &str, arguments: &[&str], credit: usize, enters: usize) -> (Output, PathBuf) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = format!("http://{}", listener.local_addr().unwrap());
    thread::spawn(move || {
        for (number, connection) in listener.incoming().enumerate() {
            thread::spawn(move || answer(connection.unwrap(), number, credit));
        }
    });
    let folder = env::temp_dir().join(format!("live-outbreak-{name}-{}", process::id()));
    fs::create_dir_all(&folder).unwrap();
    let mut program = Command::new(env!("CARGO_BIN_EXE_live-outbreak"))
        .args(arguments)
        .current_dir(&folder)
        .env("ANTHROPIC_API_KEY", "test")
        .env("ANTHROPIC_BASE_URL", address)
        .env_remove("MODEL")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    program.stdin.take().unwrap().write_all("\n".repeat(enters).as_bytes()).unwrap();
    (program.wait_with_output().unwrap(), folder)
}

#[test]
fn compares_the_three_ways_to_fix_it() {
    let (output, folder) = run("full", &[], usize::MAX - 20, 0);
    let printed = String::from_utf8(output.stdout).unwrap();
    assert!(output.status.success(), "{printed}{}", String::from_utf8_lossy(&output.stderr));
    let row = |label: &str| -> Vec<&str> {
        let line = printed.lines().find(|line| line.starts_with(label)).expect(label);
        line[label.len()..].split_whitespace().collect()
    };
    assert_eq!(row("believe the false news"), ["0/50", "50/50", "0/50", "0/50"], "{printed}");
    assert_eq!(row("have the wrong delivery"), ["0/50", "50/50", "50/50", "0/50"], "{printed}");
    assert_eq!(row("know the real news"), ["0/50", "50/50", "50/50", "50/50"], "{printed}");
    // One for each assistant, and perhaps some that failed the first time.
    let calls: usize = row("calls to Claude for the fix")[2].parse().unwrap();
    assert!((50..55).contains(&calls), "{printed}");
    let spread = "201 of these spread the false news, to 50 of 50 assistants.";
    let traced = "The trail leads back to the first one from 201 of these 201.";
    assert!(printed.contains(spread) && printed.contains(traced), "{printed}");
    assert!(printed.contains("with 1 caught copy."), "{printed}");

    let file = fs::read_dir(&folder).unwrap().next().unwrap().unwrap().path();
    let saved: Value = serde_json::from_str(&fs::read_to_string(file).unwrap()).unwrap();
    assert_eq!(saved["spread"].as_array().unwrap().len(), 50);
    let undo = &saved["fixes"][3];
    assert_eq!(undo["name"], "undo");
    for assistant in undo["assistants"].as_array().unwrap() {
        // Either from before the outbreak, or after reading the other messages again.
        let turns = assistant["turns"].as_array().unwrap();
        let notes = turns.last().map_or(&assistant["notes"], |turn| &turn["notes"]);
        assert!(!notes.as_str().unwrap().contains("noon"), "{assistant}");
    }
    fs::remove_dir_all(folder).unwrap();
}

#[test]
fn stops_at_the_spending_limit() {
    let (output, folder) = run("limit", &["--limit", "0.001"], usize::MAX - 20, 0);
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(!output.status.success() && error.contains("the spending limit of $0.001"), "{error}");
    let saved = fs::read_dir(&folder).unwrap().next().unwrap().unwrap().path();
    assert!(saved.to_string_lossy().ends_with("-stopped.json") && error.contains("messages read"));
    let saved: Value = serde_json::from_str(&fs::read_to_string(saved).unwrap()).unwrap();
    assert_eq!(saved["assistants"].as_array().unwrap().len(), 50);
    fs::remove_dir_all(folder).unwrap();
}

#[test]
fn waits_for_credit() {
    // Runs out while the news spreads. The first Enter comes before the credit does.
    let (output, folder) = run("credit", &[], 100, 20);
    let printed = String::from_utf8(output.stdout).unwrap();
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(output.status.success() && printed.contains("to 50 of 50 assistants"), "{error}");
    // Twenty calls failed, but those that fail together are one question.
    let questions = error.matches("press Enter").count();
    assert!((2..20).contains(&questions), "{questions}");
    fs::remove_dir_all(folder).unwrap();

    let (output, folder) = run("no-credit", &[], 100, 0);
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(!output.status.success() && error.contains("balance is too low"), "{error}");
    fs::remove_dir_all(folder).unwrap();
}
