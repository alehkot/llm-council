#![cfg(unix)]
use clap::Parser;
use council_cli::{
    args::{Cli, Stage},
    commands,
    config::BackendOrigin,
    http::ConfigClient,
    wire::{RunLifecycle, RunSnapshot},
};
use std::{
    io::{BufRead, BufReader},
    os::unix::fs::MetadataExt,
    process::{Child, Command, Stdio},
};
struct Backend(Child);
impl Drop for Backend {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// Skip questions until the run needs something else, and return that state.
async fn skip_questions(
    client: &mut ConfigClient,
    origin: &BackendOrigin,
    run: uuid::Uuid,
) -> RunSnapshot {
    let http = reqwest::Client::new();
    for _ in 0..500 {
        let state = commands::read(client, run, None).await.unwrap();
        match state.lifecycle {
            RunLifecycle::Queued | RunLifecycle::Running => {
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
            RunLifecycle::WaitingInput => {
                let instance = state.pending_prompt.unwrap().instance_id;
                let response = http
                    .post(format!(
                        "{}api/basic-runs/{run}/answers/{instance}",
                        origin.as_url()
                    ))
                    .header("X-API-Key", "synthetic-cli-integration")
                    .header("Content-Type", "application/json")
                    .body(r#"{"skipped":true,"responses":{}}"#)
                    .send()
                    .await
                    .unwrap();
                assert!(response.status().is_success());
            }
            _ => return state,
        }
    }
    panic!("run did not settle")
}

#[tokio::test]
async fn real_backend_commands_complete_and_reopen_without_keychain_or_providers() {
    let repo = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap();
    let home = repo.join(format!(
        "cli/target/integration-home-{}",
        std::process::id()
    ));
    std::fs::create_dir_all(&home).unwrap();
    std::env::set_var("HOME", &home);
    // If the receipt store refuses this HOME, `ask` says only that; name the cause here.
    if let Err(error) = council_cli::receipt_store::ReceiptStore::user_store() {
        let ancestors = home
            .ancestors()
            .map(|p| match std::fs::symlink_metadata(p) {
                Ok(m) => format!("{:o} uid {} {}", m.mode(), m.uid(), p.display()),
                Err(e) => format!("{e} {}", p.display()),
            });
        panic!(
            "receipt store refused HOME ({error:?}); every ancestor must be a directory owned \
             by root or this user, not group- or world-writable:\n{}",
            ancestors.collect::<Vec<_>>().join("\n")
        );
    }
    let child = Command::new("uv")
        .args(["run", "python", "tests/fixtures/serve_basic_runs.py"])
        .current_dir(repo)
        // Backend's wait() closes this pipe, which stops the fixture; killing uv
        // doesn't reach its Python child.
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .unwrap();
    let mut backend = Backend(child);
    let mut port = String::new();
    BufReader::new(backend.0.stdout.take().unwrap())
        .read_line(&mut port)
        .unwrap();
    let origin = BackendOrigin::parse(&format!("http://127.0.0.1:{}", port.trim())).unwrap();
    let mut client = ConfigClient::new(origin.clone(), "synthetic-cli-integration").unwrap();
    // The fixture listens before printing its port, so this waits for startup.
    if let Err(error) = client.basic_config().await {
        panic!("fixture backend not ready: {error}");
    }
    let ask = Cli::try_parse_from([
        "council",
        "--non-interactive",
        "ask",
        "Question",
        "--detach",
    ])
    .unwrap();
    assert_eq!(
        commands::execute(&ask, &origin, &mut client).await.unwrap(),
        0
    );
    let receipt = std::fs::read_dir(home.join(".council-receipts"))
        .unwrap()
        .filter_map(Result::ok)
        .map(|f| f.path())
        .find(|p| p.extension().is_some_and(|e| e == "json"))
        .unwrap();
    let run = uuid::Uuid::parse_str(receipt.file_stem().unwrap().to_str().unwrap()).unwrap();
    let raw = std::fs::read_to_string(&receipt).unwrap();
    assert!(!raw.contains("synthetic-cli-integration"));
    let id = run.to_string();
    let paused = Cli::try_parse_from(["council", "--non-interactive", "resume", &id]).unwrap();
    assert_eq!(
        commands::execute(&paused, &origin, &mut client)
            .await
            .unwrap(),
        3
    );
    let state = skip_questions(&mut client, &origin, run).await;
    assert_eq!(state.lifecycle, RunLifecycle::Complete, "{state:?}");
    let shown = commands::stage_text(&state, Stage::All);
    assert!(!shown.contains("did not run"), "{shown}");
    for expected in [
        "# Answers\n\n## test/a (Response A)\n\nstage1 by test/a",
        "Thin on cost.",
        "1. test/a (Response A)\n2. test/b (Response B)\n\n## test/a",
        "deliberation by test/b",
        "# Final answer\n\nFinal answer",
    ] {
        assert!(shown.contains(expected), "{expected:?} is not in:\n{shown}");
    }
    let id = run.to_string();
    for args in [
        vec!["council", "--non-interactive", "resume", &id],
        vec!["council", "show", &id],
        vec!["council", "show", &id, "--stage", "reviews"],
        vec!["council", "--json", "show", &id],
        vec!["council", "history"],
    ] {
        assert_eq!(
            commands::execute(&Cli::try_parse_from(args).unwrap(), &origin, &mut client)
                .await
                .unwrap(),
            0
        );
    }
    let output = home.join("answer.md");
    let export = Cli::try_parse_from([
        "council",
        "export",
        &id,
        "--output",
        output.to_str().unwrap(),
    ])
    .unwrap();
    assert_eq!(
        commands::execute(&export, &origin, &mut client)
            .await
            .unwrap(),
        0
    );
    assert!(std::fs::read_to_string(&output)
        .unwrap()
        .contains("Final answer"));
    assert!(commands::execute(&export, &origin, &mut client)
        .await
        .is_err());
    let mut bad_key = ConfigClient::new(origin.clone(), "wrong-key").unwrap();
    assert!(bad_key.basic_config().await.is_err());
    // A crash after local persistence but before HTTP submission recovers the same ID.
    let pending_id = uuid::Uuid::parse_str("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa").unwrap();
    let request = serde_json::from_value(serde_json::json!({
        "content": "Recovered question", "negative_prompt": null, "skill_ids": [],
        "refine": false, "interaction_policy": "persistent", "recovery_policy": "explicit_retry"
    }))
    .unwrap();
    let store = council_cli::receipt_store::ReceiptStore::user_store().unwrap();
    store.prepare(pending_id, &origin, &request).unwrap();
    let resume = Cli::try_parse_from([
        "council",
        "--non-interactive",
        "resume",
        &pending_id.to_string(),
    ])
    .unwrap();
    assert_eq!(
        commands::execute(&resume, &origin, &mut client)
            .await
            .unwrap(),
        3
    );
    assert_eq!(
        commands::read(&mut client, pending_id, None)
            .await
            .unwrap()
            .run_id,
        pending_id
    );
    assert!(matches!(
        store.load(pending_id, &origin).unwrap(),
        council_cli::receipt_store::SubmissionState::Acknowledged { .. }
    ));
    // A lost answer is sent again only with consent for exactly that call.
    let retry_id = uuid::Uuid::parse_str("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb").unwrap();
    let request = serde_json::from_value(serde_json::json!({
        "content": "Fail once", "negative_prompt": "Costs", "skill_ids": [],
        "refine": true, "interaction_policy": "persistent", "recovery_policy": "explicit_retry"
    }))
    .unwrap();
    store.prepare(retry_id, &origin, &request).unwrap();
    let id = retry_id.to_string();
    let resume = Cli::try_parse_from(["council", "--non-interactive", "resume", &id]).unwrap();
    assert_eq!(
        commands::execute(&resume, &origin, &mut client)
            .await
            .unwrap(),
        3
    );
    let stopped = skip_questions(&mut client, &origin, retry_id).await;
    let notice = stopped.retry.unwrap();
    assert_eq!(notice.operation, "stage1:test/a");
    assert_eq!(
        commands::execute(&resume, &origin, &mut client)
            .await
            .unwrap(),
        3
    );
    for (revision, expected) in [("0000000000000000", None), (&*notice.revision, Some(3))] {
        let retry = Cli::try_parse_from([
            "council",
            "--non-interactive",
            "retry",
            &id,
            "--revision",
            revision,
        ])
        .unwrap();
        let result = commands::execute(&retry, &origin, &mut client).await;
        assert_eq!(result.ok(), expected);
    }
    let finished = skip_questions(&mut client, &origin, retry_id).await;
    assert_eq!(finished.lifecycle, RunLifecycle::Complete);
    // A brainstorm shortlists ideas instead of ranking answers.
    let ideas_id = uuid::Uuid::parse_str("dddddddd-dddd-4ddd-8ddd-dddddddddddd").unwrap();
    let request = serde_json::from_value(serde_json::json!({
        "content": "Which oven?", "brainstorm_rounds": 1,
        "interaction_policy": "persistent", "recovery_policy": "explicit_retry"
    }))
    .unwrap();
    store.prepare(ideas_id, &origin, &request).unwrap();
    let id = ideas_id.to_string();
    let resume = Cli::try_parse_from(["council", "--non-interactive", "resume", &id]).unwrap();
    assert_eq!(
        commands::execute(&resume, &origin, &mut client)
            .await
            .unwrap(),
        3
    );
    let state = skip_questions(&mut client, &origin, ideas_id).await;
    assert_eq!(state.lifecycle, RunLifecycle::Complete, "{state:?}");
    let shown = commands::stage_text(&state, Stage::All);
    assert!(!shown.contains("did not run"), "{shown}");
    for expected in [
        "# Ideas by member\n\n## test/a\n\n### 1. Share an oven",
        "# Ideas\n\n## Capacity\n\n### 1. Share an oven",
        "# Shortlist\n\n1. Sell dough (idea 2)",
        "# Final answer\n\nFinal answer",
    ] {
        assert!(shown.contains(expected), "{expected:?} is not in:\n{shown}");
    }
    // Unknown here and on the backend: explained, and nothing is submitted.
    let unknown =
        Cli::try_parse_from(["council", "resume", "cccccccc-cccc-4ccc-8ccc-cccccccccccc"]).unwrap();
    let failure = commands::execute(&unknown, &origin, &mut client)
        .await
        .unwrap_err();
    assert_eq!(failure.message, "Run not found");
    std::fs::remove_dir_all(home).unwrap();
}
