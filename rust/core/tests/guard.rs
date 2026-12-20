//! Checks the guard against a much slower one that looks at the finished text.

use agentbus_core::{Guard, Reply, RuleError, Verdict};
use regex_automata::dfa::{Automaton, StartKind, dense};
use regex_automata::util::syntax;
use regex_automata::{Anchored, Input, MatchKind};

/// Feed a text in pieces. Returns what got out after each piece, and the verdict.
fn run(guard: &mut Guard, pieces: &[&str]) -> (Vec<String>, Option<(usize, u64)>) {
    let (mut reply, mut out, mut steps) = (Reply::default(), String::new(), Vec::new());
    for piece in pieces {
        let verdict = guard.push(&mut reply, piece, &mut out);
        steps.push(out.clone());
        if let Verdict::Stop { rule, at } = verdict {
            return (steps, Some((rule, at)));
        }
    }
    let verdict = guard.end(&mut reply, &mut out);
    steps.push(out);
    match verdict {
        Verdict::Continue => (steps, None),
        Verdict::Stop { rule, at } => (steps, Some((rule, at))),
    }
}

fn guard(rules: &[&str]) -> Guard {
    Guard::new(rules).unwrap()
}

#[test]
fn nothing_of_a_card_number_gets_out() {
    let mut guard = guard(&[r"\b\d{4} \d{4} \d{4} \d{4}\b"]);
    let pieces = ["Your card is ", "41", "11 11", "11 1111", " 11", "11, right?"];
    let (steps, verdict) = run(&mut guard, &pieces);
    assert_eq!(verdict, Some((0, 13)));
    assert!(steps.iter().all(|out| out == "Your card is "));
}

#[test]
fn harmless_text_waits_only_until_it_is_certain() {
    let mut guard = guard(&[r"\b\d{4} \d{4} \d{4} \d{4}\b"]);
    let (steps, verdict) = run(&mut guard, &["In 2026", " we", " sold 4111 11", "x."]);
    assert_eq!(verdict, None);
    assert_eq!(
        steps,
        [
            "In ",
            "In 2026 we",
            "In 2026 we sold ",
            "In 2026 we sold 4111 11x.",
            "In 2026 we sold 4111 11x."
        ]
    );
}

#[test]
fn the_end_of_the_reply_can_complete_a_match() {
    let mut guard = guard(&[r"\bsecret\b"]);
    assert_eq!(run(&mut guard, &["a secret"]).1, Some((0, 2)));
    assert_eq!(
        run(&mut guard, &["a secret", "ary"]),
        (vec!["a ".into(), "a secretary".into(), "a secretary".into()], None)
    );
}

#[test]
fn letters_of_all_languages_are_part_of_words() {
    let mut guard = guard(&[r"\bab\b"]);
    assert_eq!(run(&mut guard, &["éab abé", "ñ"]).1, None);
    assert_eq!(run(&mut guard, &["é ab é"]).1, Some((0, 3)));
}

#[test]
fn reports_which_rule_and_ignores_what_follows() {
    let mut guard = guard(&["(?i)rm -rf /", "DROP TABLE"]);
    let (mut reply, mut out) = (Reply::default(), String::new());
    let verdict = guard.push(&mut reply, "sql: DROP TABLE users", &mut out);
    assert_eq!(verdict, Verdict::Stop { rule: 1, at: 5 });
    assert_eq!(guard.push(&mut reply, "; RM -RF /", &mut out), Verdict::Continue);
    assert_eq!(guard.end(&mut reply, &mut out), Verdict::Continue);
    assert_eq!(out, "sql: ");
}

#[test]
fn checks_complete_texts_too() {
    let mut guard = guard(&["(?i)rm -rf /", r"\bsecret\b"]);
    assert_eq!(guard.check("a secretary"), None);
    assert_eq!(guard.check("a secret"), Some(1));
    assert_eq!(guard.check("sudo RM -RF / now"), Some(0));
}

#[test]
fn one_guard_serves_many_replies_at_once() {
    let mut guard = guard(&["stop now"]);
    let mut replies = vec![(Reply::default(), String::new()); 50];
    let text = "please stop now or later";
    let mut stopped = 0;
    for (i, char) in text.char_indices() {
        for (n, (reply, out)) in replies.iter_mut().enumerate() {
            // Every other one says "stop not" instead.
            let char = if n % 2 == 0 && i == 14 { 't' } else { char };
            if guard.push(reply, char.encode_utf8(&mut [0; 4]), out) != Verdict::Continue {
                stopped += 1;
            }
        }
    }
    assert_eq!(stopped, 25);
    for (n, (reply, out)) in replies.iter_mut().enumerate() {
        guard.end(reply, out);
        assert_eq!(out, if n % 2 == 0 { "please stop not or later" } else { "please " });
    }
}

#[test]
fn refuses_rules_that_could_never_work() {
    let error = |rules: &[&str]| Guard::new(rules).err().unwrap();
    assert!(matches!(error(&["ok", "("]), RuleError::Invalid { rule: 1, .. }));
    assert_eq!(error(&["a?"]), RuleError::MatchesNothing { rule: 0 });
    assert_eq!(error(&["a.*b"]), RuleError::Unlimited { rule: 0 });
    assert!(error(&["a.*b"]).to_string().contains("hold a reply back forever"));
}

/// A slow and simple way to say what should happen, with one automaton per rule.
struct Oracle {
    rules: Vec<dense::DFA<Vec<u32>>>,
}

impl Oracle {
    fn new(rules: &[&str]) -> Self {
        let config =
            dense::Config::new().match_kind(MatchKind::All).start_kind(StartKind::Anchored);
        // Dense automata only know the ASCII version of \b and \B.
        let syntax = syntax::Config::new().utf8(false);
        let build = |rule: &&str| {
            let rule = rule.replace(r"\b", r"(?-u:\b)").replace(r"\B", r"(?-u:\B)");
            dense::Builder::new().configure(config.clone()).syntax(syntax).build(&rule).unwrap()
        };
        Self { rules: rules.iter().map(build).collect() }
    }

    /// The length of the text at which a match that begins at `start` is complete.
    fn complete(&self, text: &str, start: usize) -> Option<usize> {
        let ends = self.rules.iter().filter_map(|rule| {
            let input = Input::new(text).range(start..).anchored(Anchored::Yes);
            let mut state = rule.start_state_forward(&input).unwrap();
            for (i, byte) in text.bytes().enumerate().skip(start) {
                state = rule.next_state(state, byte);
                // Matches are reported one byte late.
                if rule.is_match_state(state) {
                    return Some(i);
                }
                if rule.is_dead_state(state) {
                    return None;
                }
            }
            rule.is_match_state(rule.next_eoi_state(state)).then_some(text.len())
        });
        ends.min()
    }

    /// Whether more text could complete a match that begins at `start`.
    fn possible(&self, text: &str, start: usize) -> bool {
        self.rules.iter().any(|rule| {
            let input = Input::new(text).range(start..).anchored(Anchored::Yes);
            let mut state = rule.start_state_forward(&input).unwrap();
            for byte in text.bytes().skip(start) {
                state = rule.next_state(state, byte);
            }
            !rule.is_dead_state(state)
        })
    }
}

struct Random(u64);

impl Random {
    fn below(&mut self, limit: usize) -> usize {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        ((z ^ (z >> 31)) % limit as u64) as usize
    }
}

#[test]
fn agrees_with_the_slow_way_on_random_texts_cut_up_at_random() {
    let sets: &[&[&str]] = &[
        &["aab"],
        &["ab", "ba a", "c{3}"],
        &[r"\bab\b"],
        &[r"\b[ab]{2,4}c?\b", "cc a"],
        &["a[bc]{0,3}a", "b a b"],
        &["(ab|ba){2}c", "aaaa"],
        &["é[ab]é", "ab é"],
        &[r"a\b ", r"c\Bb"],
        &["^ab", "ca$"],
        &["(?i)ABc a"],
    ];
    let mut random = Random(1);
    let (mut stopped, mut held) = (0, 0);
    for rules in sets {
        let (mut guard, oracle) = (guard(rules), Oracle::new(rules));
        // The oracle doesn't know that é can be part of a word.
        let words = rules.iter().any(|rule| rule.contains('\\'));
        let alphabet: Vec<char> = if words { "abc ab" } else { "abc abé" }.chars().collect();
        for _ in 0..20_000 {
            let length = 1 + random.below(14);
            let text: String =
                (0..length).map(|_| alphabet[random.below(alphabet.len())]).collect();
            let starts: Vec<usize> = text.char_indices().map(|(i, _)| i).collect();
            let completed: Vec<(usize, usize)> = starts
                .iter()
                .filter_map(|start| Some((oracle.complete(&text, *start)?, *start)))
                .collect();

            let (mut reply, mut out, mut at) = (Reply::default(), String::new(), 0);
            let mut verdict = Verdict::Continue;
            while at < text.len() && verdict == Verdict::Continue {
                let mut end = at + 1 + random.below(4);
                while !text.is_char_boundary(end.min(text.len())) {
                    end += 1;
                }
                let end = end.min(text.len());
                verdict = guard.push(&mut reply, &text[at..end], &mut out);
                at = end;
                assert!(text.starts_with(&out), "{rules:?} {text:?} gave {out:?}");
                if verdict == Verdict::Continue {
                    // Held back from the first place where a match is still possible.
                    let so_far = &text[..at];
                    let first = starts.iter().find(|s| **s < at && oracle.possible(so_far, **s));
                    let expected = first.map_or(at, |start| *start);
                    assert_eq!(out.len(), expected, "{rules:?} {so_far:?} let out {out:?}");
                    assert_eq!(reply.held_back(), &so_far[expected..]);
                    held += usize::from(expected < at);
                }
            }
            if verdict == Verdict::Continue {
                verdict = guard.end(&mut reply, &mut out);
            }
            match completed.iter().min() {
                None => {
                    assert_eq!(verdict, Verdict::Continue, "{rules:?} {text:?}");
                    assert_eq!(out, text);
                }
                Some((_, start)) => {
                    let Verdict::Stop { rule, at } = verdict else {
                        panic!("{rules:?} missed {text:?}")
                    };
                    assert!(rule < rules.len());
                    assert_eq!(at, out.len() as u64);
                    assert!(out.len() <= *start, "{rules:?} {text:?} let out {out:?}");
                    stopped += 1;
                }
            }
        }
    }
    assert!(stopped > 20_000 && held > 20_000, "{stopped} {held}");
}
