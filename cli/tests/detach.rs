#![cfg(unix)]
//! Ctrl-C during a request. A separate test binary, because it signals its process.
use clap::Parser;
use council_cli::{args::Cli, commands, config::BackendOrigin, http::ConfigClient};
use std::time::{Duration, Instant};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};

const RUN: &str = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

#[tokio::test]
async fn ctrl_c_detaches_at_once_from_a_waiting_request() {
    let running = serde_json::json!({
        "run_id": RUN, "conversation_id": format!("cli-{RUN}"), "assistant_index": 1,
        "lifecycle": "running", "cursor": "saved", "stage": "stage1"
    })
    .to_string();
    let config = r#"{"cli_basic_api_version":1,"prompt_max_chars":100,"negative_prompt_max_chars":100,"skills_max_selected":3}"#;
    // Interrupt before the backend confirms the run, then while following it.
    for answered in [1, 2] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin =
            BackendOrigin::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let replies = [config.to_owned(), running.clone()];
        let server = tokio::spawn(async move {
            let mut requests = vec![];
            for reply in replies.iter().take(answered).map(Some).chain([None]) {
                let (mut stream, _) = listener.accept().await.unwrap();
                let mut request = Vec::new();
                while !request.ends_with(b"\r\n\r\n") {
                    request.push(stream.read_u8().await.unwrap());
                }
                requests.push(String::from_utf8(request).unwrap());
                let Some(body) = reply else {
                    // SAFETY: the command under test has installed its handler.
                    unsafe { libc::raise(libc::SIGINT) };
                    // Hold the request, as a long poll does.
                    let _ = stream.read_u8().await;
                    break;
                };
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                stream.write_all((head + body).as_bytes()).await.unwrap();
            }
            requests
        });
        let mut client = ConfigClient::new(origin.clone(), "synthetic").unwrap();
        let resume = Cli::try_parse_from(["council", "resume", RUN]).unwrap();
        let started = Instant::now();
        let result = commands::execute(&resume, &origin, &mut client).await;
        assert!(started.elapsed() < Duration::from_secs(5));
        assert_eq!(result.unwrap_or_else(|failure| failure.code), 130);
        drop(client);
        let requests = server.await.unwrap();
        assert_eq!(requests.len(), answered + 1);
        assert!(requests.iter().all(|request| !request.contains("/cancel")));
    }
}
