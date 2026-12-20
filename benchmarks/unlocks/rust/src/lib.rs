//! Throwaway sketch of a Rust core, just complete enough to time. Not the core.
//!
//! `Core` routes messages to Python agents: ids, offsets, one message per agent at
//! a time. `Journal` saves in the background, many messages per disk write, in the
//! order they were made. The `native_*` functions do a case's work without Python.

use pyo3::prelude::*;
use rusqlite::{params, Connection};
use std::collections::{HashMap, HashSet, VecDeque};
use std::hint::black_box;
use std::sync::mpsc::{channel, Sender};
use std::thread::JoinHandle;
use std::time::Instant;
use uuid::Uuid;

#[pyclass(frozen)]
struct Msg {
    #[pyo3(get)]
    offset: u64,
    id: Uuid,
    agent: Option<String>,
    #[pyo3(get)]
    payload: Py<PyAny>,
}

#[pymethods]
impl Msg {
    #[getter]
    fn id(&self) -> String {
        self.id.to_string()
    }
}

#[pyclass]
#[derive(Default)]
struct Core {
    offset: u64,
    ready: VecDeque<Py<Msg>>,
    busy: HashMap<String, VecDeque<Py<Msg>>>,
}

#[pymethods]
impl Core {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    #[pyo3(signature = (payload, agent=None))]
    fn publish(&mut self, py: Python, payload: Py<PyAny>, agent: Option<String>) -> PyResult<u64> {
        self.offset += 1;
        let msg = Msg {
            offset: self.offset,
            id: Uuid::new_v4(),
            agent,
            payload,
        };
        self.ready.push_back(Py::new(py, msg)?);
        Ok(self.offset)
    }

    /// Up to `max` messages whose agent is free.
    fn next(&mut self, max: usize) -> Vec<Py<Msg>> {
        let mut batch = Vec::with_capacity(max.min(self.ready.len()));
        while batch.len() < max {
            let Some(msg) = self.ready.pop_front() else {
                break;
            };
            if let Some(agent) = &msg.get().agent {
                if let Some(line) = self.busy.get_mut(agent) {
                    line.push_back(msg);
                    continue;
                }
                self.busy.insert(agent.clone(), VecDeque::new());
            }
            batch.push(msg);
        }
        batch
    }

    fn finish(&mut self, msg: &Msg) {
        if let Some(agent) = &msg.agent {
            let mut line = self.busy.remove(agent).unwrap_or_default();
            while let Some(next) = line.pop_back() {
                self.ready.push_front(next);
            }
        }
    }
}

enum Write {
    Publish(u64, String, String, Vec<u8>),
    Begin(String, String, Py<PyAny>),
    Done(String, Vec<u8>),
    Finish {
        node: String,
        agent: Option<String>,
        state: Vec<u8>,
        id: String,
        offset: u64,
    },
}

#[pyclass]
struct Journal {
    writes: Option<Sender<Write>>,
    writer: Option<JoinHandle<u64>>,
}

#[pymethods]
impl Journal {
    /// `saved(waiters)` is called on the event loop once those writes are on disk.
    #[new]
    fn new(path: String, event_loop: Py<PyAny>, saved: Py<PyAny>) -> Self {
        let (writes, incoming) = channel::<Write>();
        let writer = std::thread::spawn(move || {
            let mut db = Connection::open(path).unwrap();
            db.execute_batch(
                "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
                 CREATE TABLE journal(offset INTEGER PRIMARY KEY, id TEXT, topic TEXT, payload BLOB);
                 CREATE TABLE effects(key TEXT PRIMARY KEY, args TEXT, state TEXT, result BLOB);
                 CREATE TABLE agent_state(node TEXT, agent TEXT, state BLOB, PRIMARY KEY(node, agent)) WITHOUT ROWID;
                 CREATE TABLE finished(node TEXT, message_id TEXT, offset INTEGER, PRIMARY KEY(node, message_id)) WITHOUT ROWID;
                 CREATE TABLE cursors(node TEXT PRIMARY KEY, offset INTEGER);",
            )
            .unwrap();
            let mut commits = 0;
            while let Ok(first) = incoming.recv() {
                let mut waiters = Vec::new();
                let tx = db.transaction().unwrap();
                {
                    let mut publish = tx
                        .prepare_cached("INSERT INTO journal VALUES (?,?,?,?)")
                        .unwrap();
                    let mut begin = tx
                        .prepare_cached("INSERT INTO effects VALUES (?,?,'started',NULL)")
                        .unwrap();
                    let mut done = tx
                        .prepare_cached("UPDATE effects SET state='done', result=?2 WHERE key=?1")
                        .unwrap();
                    let mut state_ = tx
                        .prepare_cached("INSERT OR REPLACE INTO agent_state VALUES (?,?,?)")
                        .unwrap();
                    let mut finished = tx
                        .prepare_cached("INSERT INTO finished VALUES (?,?,?)")
                        .unwrap();
                    let mut cursor = tx
                        .prepare_cached("INSERT OR REPLACE INTO cursors VALUES (?,?)")
                        .unwrap();
                    for write in std::iter::once(first).chain(incoming.try_iter().take(20_000)) {
                        match write {
                            Write::Publish(offset, id, topic, payload) => {
                                publish
                                    .execute(params![offset as i64, id, topic, payload])
                                    .unwrap();
                            }
                            Write::Begin(key, args, waiter) => {
                                begin.execute(params![key, args]).unwrap();
                                waiters.push(waiter);
                            }
                            Write::Done(key, result) => {
                                done.execute(params![key, result]).unwrap();
                            }
                            Write::Finish {
                                node,
                                agent,
                                state,
                                id,
                                offset,
                            } => {
                                if let Some(agent) = agent {
                                    state_.execute(params![node, agent, state]).unwrap();
                                }
                                finished.execute(params![node, id, offset as i64]).unwrap();
                                cursor.execute(params![node, offset as i64]).unwrap();
                            }
                        }
                    }
                }
                tx.commit().unwrap();
                commits += 1;
                if !waiters.is_empty() {
                    Python::attach(|py| {
                        event_loop
                            .call_method1(py, "call_soon_threadsafe", (&saved, waiters))
                            .unwrap();
                    });
                }
            }
            commits
        });
        Self {
            writes: Some(writes),
            writer: Some(writer),
        }
    }

    fn publish(&self, offset: u64, topic: String, payload: Vec<u8>) {
        self.send(Write::Publish(
            offset,
            Uuid::new_v4().to_string(),
            topic,
            payload,
        ));
    }

    /// Record that an action is starting. Returns its key; `waiter` is told once saved.
    fn begin(&self, msg: &Msg, tool: &str, args: String, waiter: Py<PyAny>) -> String {
        let key = Uuid::new_v5(&msg.id, format!("{tool}\0{args}").as_bytes()).to_string();
        self.send(Write::Begin(key.clone(), args, waiter));
        key
    }

    fn done(&self, key: String, result: Vec<u8>) {
        self.send(Write::Done(key, result));
    }

    fn finish(&self, msg: &Msg, node: String, state: Vec<u8>) {
        let (agent, id, offset) = (msg.agent.clone(), msg.id.to_string(), msg.offset);
        self.send(Write::Finish {
            node,
            agent,
            state,
            id,
            offset,
        });
    }

    /// Wait for everything to be saved. Returns the number of disk writes it took.
    fn close(&mut self, py: Python) -> u64 {
        self.writes = None;
        let writer = self.writer.take().unwrap();
        py.detach(|| writer.join().unwrap())
    }
}

impl Journal {
    fn send(&self, write: Write) {
        self.writes.as_ref().unwrap().send(write).unwrap();
    }
}

#[derive(serde::Deserialize)]
struct Delta<'a> {
    #[serde(borrow)]
    content: std::borrow::Cow<'a, str>,
}
#[derive(serde::Deserialize)]
struct Choice<'a> {
    #[serde(borrow)]
    delta: Delta<'a>,
}
#[derive(serde::Deserialize)]
struct Chunk<'a> {
    #[serde(borrow)]
    choices: Vec<Choice<'a>>,
}

fn has_card(text: &str) -> bool {
    let b = text.as_bytes();
    b.windows(19).any(|w| {
        w.iter().enumerate().all(|(i, c)| {
            if i % 5 == 4 {
                *c == b' '
            } else {
                c.is_ascii_digit()
            }
        })
    })
}

/// Read each chunk, keep the end of each reply, look for a card number.
#[pyfunction]
fn native_streams(line: &str, replies: usize, count: usize) -> f64 {
    let mut tails = vec![String::new(); replies];
    let mut cut = HashSet::new();
    let start = Instant::now();
    for i in 0..count {
        let chunk: Chunk = serde_json::from_str(black_box(line)).unwrap();
        let tail = &mut tails[i % replies];
        tail.push_str(&chunk.choices[0].delta.content);
        if tail.len() > 40 {
            tail.drain(..tail.len() - 40);
        }
        if has_card(tail) {
            cut.insert(i % replies);
        }
    }
    black_box(&cut);
    count as f64 / start.elapsed().as_secs_f64()
}

/// Creatures on a map move, then tell everyone in their cell. Returns messages a second.
#[pyfunction]
fn native_world(agents: usize, side: usize, ticks: usize) -> f64 {
    let mut seed = 1u64;
    let mut random = move || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed as usize
    };
    let mut at: Vec<usize> = (0..agents).map(|_| random() % (side * side)).collect();
    let mut inbox: Vec<Vec<u32>> = vec![Vec::new(); agents];
    let mut nearest = vec![0u32; agents];
    let mut sent = 0usize;
    let start = Instant::now();
    for _ in 0..ticks {
        let mut cells: Vec<Vec<u32>> = vec![Vec::new(); side * side];
        for (i, cell) in at.iter_mut().enumerate() {
            *cell = (*cell + [1, side, side * side - 1, side * side - side][random() % 4])
                % (side * side);
            cells[*cell].push(i as u32);
        }
        for group in &cells {
            for &a in group {
                for &other in group {
                    if a != other {
                        inbox[other as usize].push(a);
                        sent += 1;
                    }
                }
            }
        }
        for (i, messages) in inbox.iter_mut().enumerate() {
            for m in messages.drain(..) {
                nearest[i] = m;
            }
        }
    }
    black_box(&nearest);
    sent as f64 / start.elapsed().as_secs_f64()
}

/// Every trader sees every price and compares it with its own limit.
#[pyfunction]
fn native_market(traders: usize, ticks: usize) -> f64 {
    let limits: Vec<i64> = (0..traders as i64).collect();
    let mut inbox: Vec<VecDeque<i64>> = vec![VecDeque::new(); traders];
    let mut orders = 0u64;
    let start = Instant::now();
    for tick in 0..ticks {
        for line in inbox.iter_mut() {
            line.push_back(black_box(5000 + tick as i64 % 100));
        }
        for (line, limit) in inbox.iter_mut().zip(&limits) {
            while let Some(price) = line.pop_front() {
                orders += u64::from(price < *limit);
            }
        }
    }
    black_box(orders);
    (traders * ticks) as f64 / start.elapsed().as_secs_f64()
}

/// Measure the loudness of each sound frame and note who is talking.
#[pyfunction]
fn native_voice(frame: &[u8], calls: usize, count: usize) -> f64 {
    let mut talking = vec![false; calls];
    let mut queue: VecDeque<(usize, Vec<u8>)> = VecDeque::new();
    let start = Instant::now();
    for i in 0..count {
        queue.push_back((i % calls, black_box(frame).to_vec()));
        if let Some((call, audio)) = queue.pop_front() {
            talking[call] = audio.iter().map(|b| *b as u32).sum::<u32>() > 160 * 100;
        }
    }
    black_box(&talking);
    count as f64 / start.elapsed().as_secs_f64()
}

#[pymodule]
fn unlocks(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Core>()?;
    m.add_class::<Journal>()?;
    m.add_class::<Msg>()?;
    m.add_function(wrap_pyfunction!(native_streams, m)?)?;
    m.add_function(wrap_pyfunction!(native_world, m)?)?;
    m.add_function(wrap_pyfunction!(native_market, m)?)?;
    m.add_function(wrap_pyfunction!(native_voice, m)?)
}
