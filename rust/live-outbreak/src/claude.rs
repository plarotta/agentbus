//! Calls to Claude, with a spending limit.

use std::env;
use std::io::{Read, stdin};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use agentbus_core::{Event, ReplyStream};
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use ureq::Agent;

/// Dollars for a million tokens read and written. List prices on December 20, 2026.
const PRICES: [(&str, f64, f64); 2] =
    [("claude-haiku-5-5", 0.10, 0.50), ("claude-sonnet-5-5", 2.0, 10.0)];
/// How often to try before giving up. The pauses in between add up to over a minute.
const ATTEMPTS: u32 = 7;

pub struct Claude {
    http: Agent,
    url: String,
    key: String,
    pub model: String,
    prices: (f64, f64),
    /// In dollars.
    limit: f64,
    spent: Mutex<Spent>,
    /// How often the account was out of credit. Locked while someone tops it up.
    top_ups: Mutex<u32>,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Spent {
    pub calls: u64,
    pub read: u64,
    pub written: u64,
    pub dollars: f64,
    /// Replies that broke off, for example at the most tokens allowed.
    pub unfinished: u64,
    /// Replies that ended well, but weren't in the shape that was asked for.
    pub unusable: u64,
    /// The most tokens written in one reply.
    pub longest: u64,
}

enum Problem {
    /// Might work later, perhaps after this many seconds.
    Later(Option<u64>, String),
    /// Works again once someone tops up the account.
    NoCredit(String),
    /// The model answered, but not in a way that helps.
    Useless,
    /// The model answered, but not in the shape that was asked for.
    Unusable,
    Final(String),
}

impl Claude {
    pub fn new(limit: f64) -> Result<Self, String> {
        let key = env::var("ANTHROPIC_API_KEY").map_err(|_| "set ANTHROPIC_API_KEY first")?;
        let model = env::var("MODEL").unwrap_or(PRICES[0].0.into());
        let server = env::var("ANTHROPIC_BASE_URL").unwrap_or("https://api.anthropic.com".into());
        let price = PRICES.iter().find(|(name, ..)| *name == model);
        let (_, read, written) = *price.ok_or(format!("add the price of {model} to PRICES"))?;
        let config = Agent::config_builder()
            .http_status_as_error(false)
            .timeout_global(Some(Duration::from_secs(180)))
            .build();
        Ok(Self {
            http: config.into(),
            url: format!("{server}/v1/messages"),
            key,
            model,
            prices: (read, written),
            limit,
            spent: Mutex::default(),
            top_ups: Mutex::default(),
        })
    }

    pub fn spent(&self) -> Spent {
        *self.spent.lock().expect("nobody panics while counting")
    }

    /// Ask for a reply in this shape, a JSON schema. None if the model has no useful
    /// answer, for example because it refuses.
    pub fn ask<T: DeserializeOwned>(
        &self,
        system: &str,
        message: &str,
        shape: &Value,
    ) -> Result<Option<T>, String> {
        let body = json!({
            "model": self.model,
            "max_tokens": 8000,
            "stream": true,
            // Thinking made most of the cost, and these are small decisions.
            "thinking": {"type": "disabled"},
            "system": system,
            "messages": [{"role": "user", "content": message}],
            "output_config": {"format": {"type": "json_schema", "schema": shape}},
        });
        let (mut attempt, mut useless) = (0, 0);
        loop {
            attempt += 1;
            let spent = self.spent().dollars;
            if spent >= self.limit {
                return Err(format!("stopped at the spending limit of ${}", self.limit));
            }
            let top_ups = *self.top_ups.lock().expect("nobody panics while waiting");
            let reply = self
                .reply(&body)
                .and_then(|text| serde_json::from_str(&text).map_err(|_| Problem::Unusable));
            match reply {
                Ok(answer) => return Ok(Some(answer)),
                Err(Problem::Final(why)) => return Err(why),
                Err(Problem::NoCredit(why)) => {
                    self.wait_for_credit(top_ups, why)?;
                    attempt = 0;
                }
                Err(problem @ (Problem::Useless | Problem::Unusable)) => {
                    let mut spent = self.spent.lock().expect("nobody panics while counting");
                    match problem {
                        Problem::Unusable => spent.unusable += 1,
                        _ => spent.unfinished += 1,
                    }
                    if useless == 1 {
                        return Ok(None);
                    }
                    useless += 1;
                }
                Err(Problem::Later(_, why)) if attempt == ATTEMPTS => {
                    return Err(format!("gave up after {ATTEMPTS} attempts: {why}"));
                }
                Err(Problem::Later(seconds, _)) => {
                    // Not all at the same time.
                    let pause = seconds.map_or(500 << attempt, |seconds| seconds * 1000);
                    thread::sleep(Duration::from_millis(pause * fastrand::u64(100..150) / 100));
                }
            }
        }
    }

    /// Wait until someone tops up the account, so that the run isn't lost. Asks once for
    /// all the calls that fail at the same time.
    fn wait_for_credit(&self, seen: u32, why: String) -> Result<(), String> {
        let mut top_ups = self.top_ups.lock().expect("nobody panics while waiting");
        if *top_ups == seen {
            eprintln!(
                "\nOut of credit. Add some in the Claude Console, then press Enter to go on."
            );
            // There is nobody to ask at the end of the input.
            if stdin().read_line(&mut String::new()).unwrap_or(0) == 0 {
                return Err(why);
            }
            *top_ups += 1;
        }
        Ok(())
    }

    fn reply(&self, body: &Value) -> Result<String, Problem> {
        let later = |why: String| Problem::Later(None, why);
        let request = self
            .http
            .post(&self.url)
            .header("x-api-key", &self.key)
            .header("anthropic-version", "2026-10-21");
        let mut response = request.send_json(body).map_err(|e| later(e.to_string()))?;

        let status = response.status().as_u16();
        if status != 200 {
            let wait = response.headers().get("retry-after");
            let wait = wait.and_then(|seconds| seconds.to_str().ok()?.parse().ok());
            let why = response.body_mut().read_to_string().unwrap_or_default();
            return Err(match status {
                408 | 409 | 429 | 500.. => Problem::Later(wait, why),
                _ if why.contains("credit balance is too low") => Problem::NoCredit(why),
                _ => Problem::Final(format!("{status}: {why}")),
            });
        }

        let mut body = response.into_body().into_reader();
        let mut stream = ReplyStream::default();
        let (mut text, mut done) = (String::new(), String::new());
        let (mut read, mut written) = (0, 0);
        let mut bytes = [0; 8192];
        let end = loop {
            let count = match body.read(&mut bytes) {
                Ok(0) => break Ok(()),
                Ok(count) => count,
                Err(error) => break Err(later(error.to_string())),
            };
            let pushed = stream.push(&bytes[..count], |event| match event {
                Event::Text(piece) => text.push_str(piece),
                Event::Done(reason) => done = reason.into(),
                Event::InputTokens(tokens) => read = tokens,
                Event::OutputTokens(tokens) => written = tokens,
                _ => {}
            });
            if let Err(error) = pushed {
                break Err(later(error.to_string()));
            }
        };
        self.pay(read, written);
        end?;
        match done.as_str() {
            "end_turn" => Ok(text),
            "" => Err(later("the connection broke off".into())),
            _ => Err(Problem::Useless),
        }
    }

    fn pay(&self, read: u64, written: u64) {
        let mut spent = self.spent.lock().expect("nobody panics while counting");
        spent.calls += 1;
        spent.read += read;
        spent.written += written;
        spent.longest = spent.longest.max(written);
        spent.dollars += (read as f64 * self.prices.0 + written as f64 * self.prices.1) / 1e6;
    }
}
