//! Consultation commands. Backend execution is independent of this process.
use crate::{
    args::{Cli, Command, Stage},
    config::BackendOrigin,
    http::{ConfigClient, ProbeError, RunError},
    output::terminal_text,
    prompt::{Collected, Limits},
    prompt_terminal::{collect_from_terminal, confirm},
    receipt_store::{ReceiptStore, StoreError, SubmissionState},
    signals::{interrupted, is_interrupted, SignalGuard},
    wire::{PromptType, RunLifecycle, RunReceipt, RunSnapshot},
};
use reqwest::Method;
use serde_json::{json, Value};
use std::{
    fmt::Display,
    fs::OpenOptions,
    io::{Read, Write},
    os::unix::fs::OpenOptionsExt,
    time::Duration,
};
use uuid::Uuid;

/// Seconds to wait before each attempt to reach a backend that went away.
const RECONNECT_DELAYS: [u64; 6] = [1, 2, 4, 8, 15, 30];

/// A command that did not succeed: its exit code and what to tell the user.
#[derive(Debug)]
pub struct Failure {
    pub code: u8,
    pub message: String,
}
impl Failure {
    /// Stable name of the failure for --json.
    pub fn kind(&self) -> &'static str {
        match self.code {
            2 => "invalid_input",
            130 => "interrupted",
            _ => "consultation",
        }
    }
}
impl<E: Display> From<E> for Failure {
    fn from(error: E) -> Self {
        Self {
            code: 1,
            message: error.to_string(),
        }
    }
}

fn store_error(_: StoreError) -> Failure {
    "Local submission receipt unavailable or unsafe; no new submission was sent.".into()
}
/// A closed pipe is reported, not a crash; the run is unaffected either way.
fn print(text: impl Display) -> Result<(), Failure> {
    writeln!(std::io::stdout(), "{text}").map_err(|_| "Could not write the result.".into())
}
fn command(origin: &BackendOrigin, arguments: impl Display) -> String {
    format!("council --backend-url '{}' {arguments}", origin.as_url())
}
fn decode(bytes: &[u8], run: Uuid) -> Result<RunSnapshot, RunError> {
    serde_json::from_slice(bytes)
        .ok()
        .filter(|state: &RunSnapshot| {
            state.run_id == run
                && state.conversation_id.as_str() == format!("cli-{run}")
                && state.assistant_index == Some(1)
        })
        .ok_or(RunError::InvalidRun)
}
/// Read a run now, or with a cursor, once it differs from what that cursor saw.
pub async fn read(
    client: &mut ConfigClient,
    run: Uuid,
    cursor: Option<&str>,
) -> Result<RunSnapshot, RunError> {
    let query = cursor
        .map(|c| vec![("cursor", c), ("wait", "25")])
        .unwrap_or_default();
    let bytes = client
        .basic_request(Method::GET, Some(run), "", &query, None)
        .await?;
    decode(&bytes, run)
}
async fn mutate(
    client: &mut ConfigClient,
    run: Uuid,
    suffix: &str,
    body: Option<Value>,
) -> Result<RunSnapshot, RunError> {
    let bytes = client
        .basic_request(Method::POST, Some(run), suffix, &[], body)
        .await?;
    decode(&bytes, run)
}
/// Unless `reply` arrived, repeat a request until the backend, which may be restarting,
/// replies. Every request sent here is one the backend accepts twice without effect.
async fn insist(
    client: &mut ConfigClient,
    run: Uuid,
    suffix: &str,
    body: Option<Value>,
    mut reply: Result<RunSnapshot, RunError>,
) -> Result<RunSnapshot, RunError> {
    for delay in RECONNECT_DELAYS {
        let Err(RunError::Transport(
            error @ (ProbeError::Connection | ProbeError::Timeout | ProbeError::InvalidResponse),
        )) = reply
        else {
            return reply;
        };
        eprintln!("Trying again in {delay} s. {error}");
        tokio::time::sleep(Duration::from_secs(delay)).await;
        reply = mutate(client, run, suffix, body.clone()).await;
        if reply.is_ok() {
            eprintln!("Reconnected.");
        }
    }
    reply
}
/// Send the user's answer or consent. If the backend refuses it, for example because
/// another terminal was first, say why and look at the run again.
async fn decide(
    client: &mut ConfigClient,
    run: Uuid,
    route: &str,
    decision: Value,
) -> Result<RunSnapshot, RunError> {
    let reply = mutate(client, run, route, Some(decision.clone())).await;
    match insist(client, run, route, Some(decision), reply).await {
        Err(RunError::Refused(409, reason)) => {
            eprintln!("{reason}");
            mutate(client, run, "/resume", None).await
        }
        Ok(state) => {
            // Real models can take a minute to finish the next visible step.
            eprintln!("Accepted; the council continues.");
            Ok(state)
        }
        failed => failed,
    }
}
/// Wait for the run to change, riding out a backend that restarts meanwhile.
async fn next(client: &mut ConfigClient, seen: &RunSnapshot) -> Result<RunSnapshot, RunError> {
    let reply = read(client, seen.run_id, Some(&seen.cursor)).await;
    // A restarted backend leaves the run paused. Rejoining repeats no model call.
    insist(client, seen.run_id, "/resume", None, reply).await
}
async fn submit(
    client: &mut ConfigClient,
    origin: &BackendOrigin,
    store: &ReceiptStore,
    run: Uuid,
    payload: Value,
) -> Result<RunSnapshot, Failure> {
    let bytes = client
        .basic_request(Method::PUT, Some(run), "", &[], Some(payload))
        .await?;
    let state = decode(&bytes, run)?;
    store
        .acknowledge(
            run,
            origin,
            &RunReceipt {
                run_id: run,
                conversation_id: state.conversation_id.clone(),
                assistant_index: state.assistant_index,
                lifecycle: state.lifecycle.clone(),
            },
        )
        .map_err(|_| "The backend accepted this run, but its local acknowledgment could not be saved. Use the printed resume command; do not repeat ask.")?;
    Ok(state)
}
fn history_line(state: &RunSnapshot) -> String {
    let summary_text = |key: &str| -> String {
        let text = state
            .provenance
            .get(key)
            .and_then(Value::as_str)
            .unwrap_or_default();
        terminal_text(&text.split_whitespace().collect::<Vec<_>>().join(" "))
    };
    let date = summary_text("created_at");
    let question = summary_text("question_excerpt");
    let mut row = format!("{} {:?}", state.run_id, state.lifecycle);
    for part in [date, question] {
        if !part.is_empty() {
            row.push(' ');
            row.push_str(&part);
        }
    }
    row
}
/// Where the run is, for stderr: the stage and how many of its calls are finished.
fn progress(state: &RunSnapshot) -> String {
    if state.lifecycle == RunLifecycle::Queued {
        return "Queued".to_owned();
    }
    let stage = state.stage.as_deref().unwrap_or_default();
    let members = state.provenance.get("progress").map(|all| &all[stage]);
    let count = |key: &str| members.and_then(|counts| counts[key].as_u64());
    let mut line = match stage {
        "stage1" => "Answers",
        "negative" => "Critiques",
        "stage2" => "Peer reviews",
        "deliberation" => "Revisions",
        "directions" => "Directions",
        "brainstorm" => "Ideas",
        "grooming" => "Grooming",
        "shortlist" => "Shortlist",
        "stage3" => "Final answer",
        "complete" => "Complete",
        _ => "Preparing",
    }
    .to_owned();
    if stage == "brainstorm" {
        let board = state.stages.get("brainstorm");
        let groomed = board.and_then(|board| board["rounds_groomed"].as_u64());
        line += &format!(", round {}", groomed.unwrap_or(0) + 1);
    }
    if let (Some(completed), Some(total)) = (count("completed"), count("total")) {
        line += &format!(": {completed} of {total}");
        if let Some(failed) = count("failed").filter(|failed| *failed > 0) {
            line += &format!(" ({failed} failed)");
        }
    }
    line
}
/// Saved stage results as Markdown. Stages that did not run are named as such.
pub fn stage_text(state: &RunSnapshot, stage: Stage) -> String {
    let stages = json!(state.stages);
    let board = &stages["brainstorm"];
    let (title, entries, key) = match stage {
        Stage::Answers if board.is_object() => ("Ideas by member", &stages["stage1"], "response"),
        Stage::Answers => ("Answers", &stages["stage1"], "response"),
        Stage::Negative => (
            "Critiques",
            &stages["negative"]["evaluations"],
            "evaluation",
        ),
        Stage::Reviews => ("Peer reviews", &stages["stage2"], "ranking"),
        Stage::Deliberation => ("Revisions", &stages["deliberation"]["results"], "revised"),
        Stage::Ideas => ("Ideas", &board["ideas"], "details"),
        Stage::All => {
            let planned = if board.is_object() {
                vec![Stage::Answers, Stage::Ideas]
            } else {
                vec![
                    Stage::Answers,
                    Stage::Negative,
                    Stage::Reviews,
                    Stage::Deliberation,
                ]
            };
            return planned
                .into_iter()
                .map(|stage| stage_text(state, stage))
                .chain([format!(
                    "# Final answer\n\n{}",
                    final_answer(state).unwrap_or("Not written yet.")
                )])
                .collect::<Vec<_>>()
                .join("\n\n");
        }
    };
    let ended = matches!(
        state.lifecycle,
        RunLifecycle::Complete | RunLifecycle::Failed | RunLifecycle::Cancelled
    );
    let missing = if ended {
        "This stage did not run."
    } else {
        "This stage has not run yet."
    };
    let Some(entries) = entries.as_array() else {
        return format!("# {title}\n\n{missing}");
    };
    if matches!(stage, Stage::Ideas) {
        return ideas_text(entries, board, missing);
    }
    // Members see each other only as "Response A"; name the model behind each label.
    let labels = state.provenance.get("labels").and_then(Value::as_object);
    let name = |model: &Value| {
        let label = labels.and_then(|all| all.iter().find(|(_, owner)| *owner == model));
        let model = model.as_str().unwrap_or("Unknown member");
        label.map_or(model.to_owned(), |(label, _)| format!("{model} ({label})"))
    };
    let mut parts = vec![format!("# {title}")];
    let ranking = state.provenance.get("ranking").and_then(Value::as_array);
    if let (Stage::Reviews, Some([first, rest @ ..])) = (stage, ranking.map(Vec::as_slice)) {
        let mut places = format!("1. {}", name(first));
        for (model, place) in rest.iter().zip(2..) {
            places += &format!("\n{place}. {}", name(model));
        }
        parts.push(places);
    }
    for entry in entries {
        parts.push(format!("## {}", name(&entry["model"])));
        parts.push(entry[key].as_str().unwrap_or("No answer.").to_owned());
    }
    parts.join("\n\n")
}
/// A brainstorm's groomed ideas, then the chairman's shortlist and reasons.
fn ideas_text(ideas: &[Value], board: &Value, missing: &str) -> String {
    let text = |value: &Value| value.as_str().unwrap_or_default().to_owned();
    let list = |key: &str| board[key].as_array().cloned().unwrap_or_default();
    let mut parts = vec!["# Ideas".to_owned()];
    let mut theme = &Value::Null;
    for idea in ideas {
        if idea["theme"] != *theme {
            theme = &idea["theme"];
            parts.push(format!("## {}", text(theme)));
        }
        parts.push(format!("### {}. {}", idea["id"], text(&idea["title"])));
        parts.push(text(&idea["details"]));
    }
    if board["stopped_early"] == true {
        parts.push(format!(
            "Stopped after round {} of {}, because it added almost nothing new.",
            board["rounds_done"], board["rounds"]
        ));
    }
    parts.push("# Shortlist".to_owned());
    let places: Vec<_> = (list("shortlist").iter().zip(1..))
        .map(|(id, place)| {
            let idea = ideas.iter().find(|idea| idea["id"] == *id);
            let title = idea.map(|idea| text(&idea["title"])).unwrap_or_default();
            format!("{place}. {title} (idea {id})")
        })
        .collect();
    parts.push(if board["skip_shortlist"] == true {
        "Skipped, so every idea is an option.".to_owned()
    } else if board["shortlist"].is_null() {
        missing.to_owned()
    } else if places.is_empty() {
        "There is no shortlist.".to_owned()
    } else {
        places.join("\n")
    });
    parts.push(text(&board["reasons"]));
    parts.retain(|part| !part.is_empty());
    parts.join("\n\n")
}
fn final_answer(state: &RunSnapshot) -> Option<&str> {
    let stage3 = state.stages.get("stage3")?;
    stage3.get("current").unwrap_or(stage3)["response"].as_str()
}

fn display(state: &RunSnapshot, json_output: bool, stage: Option<Stage>) -> Result<(), Failure> {
    if json_output {
        return print(json!(state));
    }
    if let Some(stage) = stage {
        return print(terminal_text(&stage_text(state, stage)));
    }
    if let Some(answer) = final_answer(state) {
        return print(terminal_text(answer));
    }
    let error = state.error.as_deref().map(|error| format!("\n{error}"));
    print(terminal_text(&format!(
        "{}: {:?} ({}){}",
        state.run_id,
        state.lifecycle,
        state.stage.as_deref().unwrap_or("pending"),
        error.unwrap_or_default()
    )))
}

/// Follow a run until it ends or needs something its user did not give. `seen`
/// always holds its latest state, also when Ctrl-C drops this in mid-request.
async fn follow(
    cli: &Cli,
    origin: &BackendOrigin,
    client: &mut ConfigClient,
    seen: &mut Option<RunSnapshot>,
    mut state: RunSnapshot,
) -> Result<u8, Failure> {
    let run = state.run_id;
    let mut shown = String::new();
    loop {
        let state_now = &*seen.insert(state);
        let line = progress(state_now);
        if line != shown {
            eprintln!("{line}");
            shown = line;
        }
        state = match state_now.lifecycle {
            RunLifecycle::Complete => return Ok(0),
            RunLifecycle::Failed | RunLifecycle::Cancelled => return Ok(1),
            RunLifecycle::NeedsRetry => {
                let notice = state_now.retry.as_ref().ok_or("Missing retry notice")?;
                eprintln!("{}", terminal_text(&notice.explanation));
                if cli.non_interactive || !confirm("Send it again?") {
                    let revision = terminal_text(&notice.revision);
                    eprintln!(
                        "To send it again: {}",
                        command(origin, format!("retry {run} --revision {revision}"))
                    );
                    return Ok(if is_interrupted() { 130 } else { 3 });
                }
                let consent = json!({"revision": notice.revision});
                decide(client, run, "/retry", consent).await?
            }
            RunLifecycle::WaitingInput => {
                let pending = state_now.pending_prompt.as_ref().ok_or("Missing prompt")?;
                if pending.prompt.prompt_type == PromptType::ResponseReview {
                    eprintln!(
                        "To read the answers: {}",
                        command(origin, format!("show {run} --stage answers"))
                    );
                }
                let limits = Limits {
                    fields: 100,
                    options_per_field: 1000,
                    text_chars: 100_000,
                };
                let collected = collect_from_terminal(run, pending, !cli.non_interactive, limits)
                    .map_err(|_| {
                    "The backend asked something this client cannot show. Update the CLI."
                })?;
                let Collected::Answer {
                    instance_id,
                    answer,
                    ..
                } = collected
                else {
                    eprintln!(
                        "Waiting for your answer: {}",
                        terminal_text(&pending.prompt.title)
                    );
                    return Ok(if is_interrupted() { 130 } else { 3 });
                };
                let route = format!("/answers/{instance_id}");
                decide(client, run, &route, json!(answer)).await?
            }
            RunLifecycle::Queued | RunLifecycle::Running | RunLifecycle::Cancelling => {
                next(client, state_now).await?
            }
        };
    }
}

/// Run one command and return its exit code. The injectable client keeps tests off
/// the user's Keychain and real backend.
pub async fn execute(
    cli: &Cli,
    origin: &BackendOrigin,
    client: &mut ConfigClient,
) -> Result<u8, Failure> {
    let mut seen = None;
    let result = tokio::select! {
        result = dispatch(cli, origin, client, &mut seen) => result,
        () = interrupted() => Ok(130),
    };
    let Some(state) = seen else {
        return match result {
            Ok(130) => Err(Failure {
                code: 130,
                message: "Interrupted before the backend confirmed the run.".to_owned(),
            }),
            result => result,
        };
    };
    let ended = matches!(
        state.lifecycle,
        RunLifecycle::Complete | RunLifecycle::Failed | RunLifecycle::Cancelled
    );
    if !ended {
        let resume = command(origin, format!("resume {}", state.run_id));
        eprintln!("The run is kept on the backend. Continue: {resume}");
    }
    let code = result?;
    // Without --json, stdout is only ever the final answer.
    if cli.json || state.lifecycle == RunLifecycle::Complete {
        display(&state, cli.json, None)?;
    } else if ended {
        let reason = state.error.as_deref().unwrap_or("The run was cancelled.");
        let saved = command(origin, format!("show {} --stage all", state.run_id));
        eprintln!("{}\nSaved stages: {saved}", terminal_text(reason));
    }
    Ok(code)
}

async fn dispatch(
    cli: &Cli,
    origin: &BackendOrigin,
    client: &mut ConfigClient,
    seen: &mut Option<RunSnapshot>,
) -> Result<u8, Failure> {
    let config = client.basic_config().await?;
    match &cli.command {
        Command::Ask(ask) => {
            if !config.cli_basic_requirements.is_empty() {
                return Err(format!(
                    "Basic runs require backend settings: {}",
                    terminal_text(&config.cli_basic_requirements.join(", "))
                )
                .into());
            }
            // Opened first: a question written in the editor must have somewhere to go.
            let store = ReceiptStore::user_store().map_err(store_error)?;
            let request =
                crate::ask_input::prepare(ask, &config, cli.non_interactive).map_err(|error| {
                    Failure {
                        code: 2,
                        message: error.to_string(),
                    }
                })?;
            let _signals = SignalGuard::install()?;
            let mut bytes = [0u8; 16];
            std::fs::File::open("/dev/urandom")
                .and_then(|mut f| f.read_exact(&mut bytes))
                .map_err(|_| "Could not generate run identity")?;
            let run = uuid::Builder::from_random_bytes(bytes).into_uuid();
            store.prepare(run, origin, &request).map_err(store_error)?;
            eprintln!(
                "Run {run}\nReconnect: {}",
                command(origin, format!("resume {run}"))
            );
            let state = submit(client, origin, &store, run, json!(request)).await?;
            if ask.detach {
                display(&state, cli.json, None)?;
                return Ok(0);
            }
            follow(cli, origin, client, seen, state).await
        }
        Command::Resume { run } => {
            let _signals = SignalGuard::install()?;
            let state = match mutate(client, *run, "/resume", None).await {
                Err(RunError::Refused(404 | 409, reason)) => {
                    // The backend may never have received it. Only the exact request
                    // saved here, with its original ID and origin, may be sent again.
                    let store = ReceiptStore::user_store().map_err(store_error)?;
                    let Ok(SubmissionState::Pending { payload }) = store.load(*run, origin) else {
                        return Err(reason.into());
                    };
                    submit(
                        client,
                        origin,
                        &store,
                        *run,
                        serde_json::from_str(&payload)?,
                    )
                    .await?
                }
                reply => reply?,
            };
            follow(cli, origin, client, seen, state).await
        }
        Command::Retry { run, revision } => {
            let _signals = SignalGuard::install()?;
            let consent = json!({"revision": revision});
            let state = mutate(client, *run, "/retry", Some(consent)).await?;
            follow(cli, origin, client, seen, state).await
        }
        Command::Show { run, stage } => {
            let state = read(client, *run, None).await?;
            display(&state, cli.json, *stage)?;
            Ok(0)
        }
        Command::Cancel { run } => {
            let current = read(client, *run, None).await?;
            let revision = json!({"revision": current.cursor});
            let state = mutate(client, *run, "/cancel", Some(revision)).await?;
            display(&state, cli.json, None)?;
            Ok(0)
        }
        Command::History => {
            let bytes = client
                .basic_request(Method::GET, None, "", &[], None)
                .await?;
            let states: Vec<RunSnapshot> =
                serde_json::from_slice(&bytes).map_err(|_| "Invalid history")?;
            if cli.json {
                print(json!(states))?;
            } else {
                for state in states {
                    print(history_line(&state))?;
                }
            }
            Ok(0)
        }
        Command::Export { run, output } => {
            let bytes = client
                .basic_request(Method::GET, Some(*run), "/export", &[], None)
                .await?;
            std::str::from_utf8(&bytes).map_err(|_| "Invalid Markdown response")?;
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(output)
                .map_err(|_| "Export destination exists or cannot be created")?;
            file.write_all(&bytes)
                .and_then(|_| file.sync_all())
                .map_err(|_| "Export write failed; destination may be partial")?;
            if cli.json {
                print(json!({"run_id":run,"exported":true}))?;
            } else {
                eprintln!("Export saved.");
            }
            Ok(0)
        }
        Command::Setup | Command::Skills => Err("Unsupported command".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::DirBuilderExt;
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpListener,
    };

    #[test]
    fn history_line_keeps_one_row_and_accepts_an_old_backend() {
        let id = Uuid::nil();
        let mut state: RunSnapshot = serde_json::from_value(json!({
            "run_id": id,
            "conversation_id": "example",
            "lifecycle": "queued",
            "cursor": "saved",
            "provenance": {"created_at": "2026-11-27"}
        }))
        .unwrap();
        let expected = format!("{id} Queued 2026-11-27");
        assert_eq!(history_line(&state), expected);
        let unsafe_excerpt = json!("First\nline\t\u{001b}");
        state
            .provenance
            .insert("question_excerpt".into(), unsafe_excerpt);
        assert_eq!(
            history_line(&state),
            format!("{expected} First line \\u{{1b}}")
        );
    }

    fn state(value: Value) -> RunSnapshot {
        let mut all = json!({
            "run_id": Uuid::nil(),
            "conversation_id": format!("cli-{}", Uuid::nil()),
            "assistant_index": 1,
            "lifecycle": "running",
            "cursor": "saved"
        });
        for (key, value) in value.as_object().unwrap() {
            all[key] = value.clone();
        }
        serde_json::from_value(all).unwrap()
    }

    #[test]
    fn progress_counts_finished_members() {
        let mut run = state(json!({
            "stage": "stage2",
            "provenance": {"progress": {"stage2": {"total": 3, "completed": 2, "failed": 0}}}
        }));
        assert_eq!(progress(&run), "Peer reviews: 2 of 3");
        run.provenance.get_mut("progress").unwrap()["stage2"]["failed"] = json!(1);
        assert_eq!(progress(&run), "Peer reviews: 2 of 3 (1 failed)");
        run.stage = Some("stage3".into());
        assert_eq!(progress(&run), "Final answer");
        run.stage = Some("brainstorm".into());
        let mut counts = |completed: u8| {
            run.provenance.get_mut("progress").unwrap()["brainstorm"] =
                json!({"total": 2, "completed": completed, "failed": 0});
            progress(&run)
        };
        assert_eq!(counts(1), "Ideas, round 1: 1 of 2");
        assert_eq!(counts(2), "Ideas, round 1: 2 of 2");
        run.stages
            .insert("brainstorm".into(), json!({"rounds_groomed": 1}));
        run.provenance.get_mut("progress").unwrap()["brainstorm"]["completed"] = json!(0);
        assert_eq!(progress(&run), "Ideas, round 2: 0 of 2");
        run.lifecycle = RunLifecycle::Queued;
        assert_eq!(progress(&run), "Queued");
    }

    #[test]
    fn stages_name_members_and_say_what_did_not_run() {
        let mut run = state(json!({
            "stages": {
                "stage1": [
                    {"model": "test/a", "response": "First"},
                    {"model": "test/b", "response": null}
                ],
                "stage2": [{"model": "test/a", "ranking": "Response B wins"}]
            },
            "provenance": {
                "labels": {"Response A": "test/a", "Response B": "test/b"},
                "ranking": ["test/b", "test/a"]
            }
        }));
        assert_eq!(
            stage_text(&run, Stage::Answers),
            "# Answers\n\n## test/a (Response A)\n\nFirst\n\n## test/b (Response B)\n\nNo answer."
        );
        assert_eq!(
            stage_text(&run, Stage::Reviews),
            "# Peer reviews\n\n1. test/b (Response B)\n2. test/a (Response A)\n\n\
             ## test/a (Response A)\n\nResponse B wins"
        );
        assert!(stage_text(&run, Stage::Negative).ends_with("This stage has not run yet."));
        run.lifecycle = RunLifecycle::Failed;
        let all = stage_text(&run, Stage::All);
        assert_eq!(all.matches("This stage did not run.").count(), 2);
        assert!(all.ends_with("# Final answer\n\nNot written yet."));
        assert!(stage_text(&run, Stage::Ideas).ends_with("This stage did not run."));
    }

    #[test]
    fn a_brainstorm_shows_its_ideas_and_shortlist() {
        let mut run = state(json!({
            "stages": {
                "stage1": [{"model": "test/a", "response": "1. Share"}],
                "brainstorm": {
                    "ideas": [
                        {"id": 1, "theme": "Ovens", "title": "Share", "details": "Rent it."},
                        {"id": 2, "theme": "Ovens", "title": "Lease", "details": ""},
                        {"id": 3, "theme": "Dough", "title": "Sell", "details": ""}
                    ],
                    "shortlist": [3],
                    "reasons": "Sell pays.",
                    "rounds": 3,
                    "rounds_done": 2,
                    "stopped_early": true
                },
                "stage3": {"response": "Options"}
            }
        }));
        assert_eq!(
            stage_text(&run, Stage::All),
            "# Ideas by member\n\n## test/a\n\n1. Share\n\n\
             # Ideas\n\n## Ovens\n\n### 1. Share\n\nRent it.\n\n### 2. Lease\n\n\
             ## Dough\n\n### 3. Sell\n\n\
             Stopped after round 2 of 3, because it added almost nothing new.\n\n\
             # Shortlist\n\n1. Sell (idea 3)\n\nSell pays.\n\n\
             # Final answer\n\nOptions"
        );
        let skipped = json!({"ideas": [], "skip_shortlist": true});
        run.stages.insert("brainstorm".into(), skipped);
        assert_eq!(
            stage_text(&run, Stage::Ideas),
            "# Ideas\n\n# Shortlist\n\nSkipped, so every idea is an option."
        );
        run.stages.insert("brainstorm".into(), json!({"ideas": []}));
        assert!(stage_text(&run, Stage::Ideas).ends_with("This stage has not run yet."));
        run.lifecycle = RunLifecycle::Failed;
        assert!(stage_text(&run, Stage::Ideas).ends_with("This stage did not run."));
    }

    /// Answer one request with a status and body, or hang up without a reply.
    async fn reply(listener: &TcpListener, answer: Option<(&str, &str)>) -> String {
        let (mut stream, _) = listener.accept().await.unwrap();
        let mut request = Vec::new();
        while !request.ends_with(b"\r\n\r\n") {
            request.push(stream.read_u8().await.unwrap());
        }
        let request = String::from_utf8(request).unwrap();
        let length = request.to_ascii_lowercase().lines().find_map(|line| {
            let length = line.strip_prefix("content-length: ")?;
            length.parse::<usize>().ok()
        });
        stream
            .read_exact(&mut vec![0; length.unwrap_or(0)])
            .await
            .unwrap();
        if let Some((status, body)) = answer {
            let head = format!(
                "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            stream.write_all((head + body).as_bytes()).await.unwrap();
        }
        request
    }
    async fn listen() -> (TcpListener, BackendOrigin) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        (listener, BackendOrigin::parse(&origin).unwrap())
    }

    #[tokio::test]
    async fn a_lost_backend_is_rejoined_once_it_is_back() {
        let (listener, origin) = listen().await;
        let run = state(json!({}));
        let body = json!(state(json!({"cursor": "newer"}))).to_string();
        let server = tokio::spawn(async move {
            let poll = reply(&listener, None).await;
            (poll, reply(&listener, Some(("200 OK", &body))).await)
        });
        let mut client = ConfigClient::new(origin, "synthetic").unwrap();
        assert_eq!(next(&mut client, &run).await.unwrap().cursor, "newer");
        let (poll, rejoin) = server.await.unwrap();
        let path = format!("/api/basic-runs/{}", run.run_id);
        assert!(poll.starts_with(&format!("GET {path}?cursor=saved&wait=25 ")));
        assert!(rejoin.starts_with(&format!("POST {path}/resume ")));
    }

    #[tokio::test]
    async fn an_answer_survives_a_backend_that_was_away() {
        let (listener, origin) = listen().await;
        let run = Uuid::nil();
        let body = json!(state(json!({}))).to_string();
        let server = tokio::spawn(async move {
            let lost = reply(&listener, None).await;
            (lost, reply(&listener, Some(("200 OK", &body))).await)
        });
        let mut client = ConfigClient::new(origin, "synthetic").unwrap();
        decide(&mut client, run, "/answers/1", json!({"skipped": true}))
            .await
            .unwrap();
        let (lost, again) = server.await.unwrap();
        assert!(lost.starts_with(&format!("POST /api/basic-runs/{run}/answers/1 ")));
        assert_eq!(lost, again);
    }

    #[tokio::test]
    async fn refusals_are_explained_safely_and_not_retried() {
        let plain = ProbeError::HttpStatus(409).to_string();
        for (body, shown) in [
            (
                json!({"detail": "Settings changed\u{1b}[2J"}).to_string(),
                "Settings changed\\u{1b}[2J",
            ),
            // The key is never repeated, and nothing but an explanation is shown.
            (json!({"detail": "sent synthetic"}).to_string(), &plain),
            ("not JSON".to_owned(), &plain),
        ] {
            let (listener, origin) = listen().await;
            let server =
                tokio::spawn(async move { reply(&listener, Some(("409 Conflict", &body))).await });
            let mut client = ConfigClient::new(origin, "synthetic").unwrap();
            let refused = next(&mut client, &state(json!({}))).await.unwrap_err();
            assert_eq!(refused, RunError::Refused(409, shown.to_owned()));
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn acknowledgement_failure_reports_accepted_submission() {
        let (listener, origin) = listen().await;
        let run = Uuid::nil();
        let body = json!(state(json!({"lifecycle": "queued"}))).to_string();
        let server = tokio::spawn(async move { reply(&listener, Some(("200 OK", &body))).await });
        let root = std::env::temp_dir().join(format!("council-ack-failure-{}", std::process::id()));
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&root)
            .unwrap();
        let store = ReceiptStore::open(&root).unwrap();
        let mut client = ConfigClient::new(origin.clone(), "synthetic").unwrap();
        // A missing local record models an acknowledgment persistence failure.
        let failure = submit(
            &mut client,
            &origin,
            &store,
            run,
            json!({"content":"synthetic"}),
        )
        .await
        .unwrap_err()
        .message;
        let request = server.await.unwrap();
        std::fs::remove_dir_all(&root).unwrap();
        assert!(request.starts_with(&format!("PUT /api/basic-runs/{run} ")));
        assert!(failure.contains("accepted"), "{failure}");
        assert!(failure.contains("resume"), "{failure}");
        assert!(!failure.contains("no new submission was sent"));
    }
}
