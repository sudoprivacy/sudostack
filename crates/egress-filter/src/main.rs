//! Local, per-worker pipe protocol. Never echo input, identity, or analyzer errors.
use egress_core::{
    presidio::{PresidioAnalyzer, PresidioConfig},
    AllOf, CredentialRules, DeterministicRules, EgressClassifier, EgressRequest, FindingKind,
    GatePolicy, PersonalIdentifiers,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    env,
    io::{self, BufRead, Read, Write},
    sync::Arc,
    time::Duration,
};

const LIMIT: u64 = 4 * 1024 * 1024;
const VERSION: &str = env!("CARGO_PKG_VERSION");
const CORE: &str = include_str!("../nexus-revision");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Block {
    text: String,
    context: bool,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    blocks: Vec<Block>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Mode {
    Light,
    Balanced,
    Strict,
}
impl Mode {
    fn parse(value: &str) -> Result<Self, ()> {
        match value {
            "light" => Ok(Self::Light),
            "balanced" => Ok(Self::Balanced),
            "strict" => Ok(Self::Strict),
            _ => Err(()),
        }
    }
    fn semantic(self, context: bool) -> bool {
        self == Self::Strict || (self == Self::Balanced && context)
    }
}

struct Filter {
    local: AllOf,
    mode: Mode,
    analyzer: Option<PresidioAnalyzer>,
}
impl Filter {
    fn new(mode: Mode, endpoint: Option<String>, language: String) -> Result<Self, ()> {
        let analyzer = if mode == Mode::Light {
            None
        } else {
            let url = endpoint.ok_or(())?;
            // Parse literal loopback addresses only. No DNS or system proxies.
            let addr = url
                .strip_prefix("http://")
                .and_then(|s| s.parse::<std::net::SocketAddr>().ok())
                .ok_or(())?;
            if !addr.ip().is_loopback()
                || addr.port() == 0
                || !matches!(language.as_str(), "zh" | "en")
            {
                return Err(());
            }
            Some(
                PresidioAnalyzer::new(PresidioConfig {
                    url,
                    language,
                    score_threshold: 0.65,
                    entities: vec![],
                    timeout: Duration::from_secs(3),
                })
                .map_err(|_| ())?,
            )
        };
        let local = AllOf::new(vec![
            Arc::new(DeterministicRules::new()),
            Arc::new(CredentialRules::new()),
            Arc::new(PersonalIdentifiers),
        ]);
        Ok(Self {
            local,
            mode,
            analyzer,
        })
    }
    fn scan(&self, b: Block) -> Result<Value, ()> {
        let req = EgressRequest {
            content: b.text.as_bytes(),
            path: "",
            agent_id: "",
            zone_id: "",
        };
        let mut result = self.local.classify(&req).map_err(|_| ())?;
        if self.mode.semantic(b.context) {
            let analyzer = self.analyzer.as_ref().ok_or(())?;
            result
                .findings
                .extend(analyzer.classify_text(&b.text).map_err(|_| ())?);
        }
        let mut spans = Vec::<(usize, usize, &'static str)>::new();
        result.findings.sort_by_key(|f| f.span.start);
        for f in GatePolicy::default().actionable(&result) {
            let (start, end) = (f.span.start, f.span.end);
            if start >= end || b.text.get(start..end).is_none() {
                return Err(());
            }
            if let Some(last) = spans.last_mut() {
                if start < last.1 {
                    last.1 = last.1.max(end);
                    last.2 = "PRIVATE";
                    continue;
                }
            }
            let tag = match &f.kind {
                FindingKind::Credential(_) => "SECRET",
                FindingKind::Other(s) if s == "EMAIL" => "EMAIL",
                FindingKind::Other(s) if s == "HOME" => "HOME",
                _ => "PRIVATE",
            };
            spans.push((start, end, tag));
            if spans.len() > 4096 {
                return Err(());
            }
        }
        Ok(json!(spans))
    }
    fn answer(&self, line: &[u8]) -> Result<Value, ()> {
        let input: Request = serde_json::from_slice(line).map_err(|_| ())?;
        if input.blocks.len() > 256 {
            return Err(());
        }
        // Bound the response before allocating a full JSON tree for every block.
        let mut remaining = 16384usize;
        let mut edits = Vec::with_capacity(input.blocks.len());
        for block in input.blocks {
            let spans = self.scan(block)?;
            remaining = remaining
                .checked_sub(spans.as_array().ok_or(())?.len())
                .ok_or(())?;
            edits.push(spans);
        }
        Ok(json!({"edits":edits}))
    }
}

fn send(out: &mut impl Write, value: Value) -> Result<(), ()> {
    let data = serde_json::to_vec(&value).map_err(|_| ())?;
    if data.len() as u64 >= LIMIT {
        return Err(());
    }
    out.write_all(&data)
        .and_then(|_| out.write_all(b"\n"))
        .and_then(|_| out.flush())
        .map_err(|_| ())
}
fn serve() -> Result<(), ()> {
    let profile = env::args().nth(1).unwrap_or_else(|| "light".to_owned());
    let filter = Filter::new(
        Mode::parse(&profile)?,
        env::var("PRESIDIO_URL").ok(),
        env::var("PRESIDIO_LANGUAGE").unwrap_or_else(|_| "en".to_owned()),
    )?;
    let mut stdin = io::stdin().lock();
    let mut stdout = io::stdout().lock();
    send(
        &mut stdout,
        json!({"protocol":1,"version":VERSION,"core":CORE.trim(),"profile":profile}),
    )?;
    loop {
        let mut line = Vec::new();
        let n = stdin
            .by_ref()
            .take(LIMIT + 1)
            .read_until(b'\n', &mut line)
            .map_err(|_| ())? as u64;
        if n == 0 {
            return Ok(());
        }
        if n > LIMIT || !line.ends_with(b"\n") {
            return Err(());
        }
        let value = filter
            .answer(&line)
            .unwrap_or_else(|_| json!({"error":"scan_failed"}));
        send(&mut stdout, value)?;
    }
}
fn main() {
    if serve().is_err() {
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn light() -> Filter {
        Filter::new(Mode::Light, None, "en".into()).unwrap()
    }
    #[test]
    fn no_text_in_response() {
        let reply = light()
            .answer(
                r#"{"blocks":[{"text":"中 a@example.org /Users/ada/work","context":false}]}"#
                    .as_bytes(),
            )
            .unwrap();
        assert_eq!(reply, json!({"edits":[[[4,17,"EMAIL"],[25,28,"HOME"]]]}));
    }
    #[test]
    fn aggregate_edit_limit_is_fail_closed() {
        let block = json!({"context":false, "text":"a@example.org ".repeat(100)});
        let request = json!({"blocks":vec![block; 164]});
        assert!(light()
            .answer(&serde_json::to_vec(&request).unwrap())
            .is_err());
    }
    #[test]
    fn bad_input_and_bad_config_are_errors() {
        assert!(light().answer(br#"{"blocks":[],"text":"no"}"#).is_err());
        assert!(Mode::parse("unknown").is_err());
        assert!(Filter::new(Mode::Balanced, None, "en".into()).is_err());
        assert!(Filter::new(
            Mode::Strict,
            Some("http://example.org:5001".into()),
            "en".into()
        )
        .is_err());
    }
    #[test]
    fn selection_is_deterministic() {
        assert!(!Mode::Light.semantic(true));
        assert!(!Mode::Balanced.semantic(false));
        assert!(Mode::Balanced.semantic(true));
        assert!(Mode::Strict.semantic(false));
    }
    #[test]
    fn failure_is_never_clean() {
        let filter = Filter::new(
            Mode::Balanced,
            Some("http://127.0.0.1:1".into()),
            "en".into(),
        )
        .unwrap();
        assert!(filter
            .scan(Block {
                text: "some prose".into(),
                context: true
            })
            .is_err());
        assert_eq!(
            filter
                .scan(Block {
                    text: "some prose".into(),
                    context: false
                })
                .unwrap(),
            json!([])
        );
    }
}
