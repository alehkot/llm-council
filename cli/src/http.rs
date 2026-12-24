//! Origin-bound requests to the local backend. No credential store.
use std::{fmt, time::Duration};

use reqwest::{header::HeaderValue, redirect::Policy, Client, StatusCode};

use crate::{
    config::{BackendConfig, BackendOrigin, REQUIRED_API_VERSION},
    output::terminal_text,
};

pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(35);
pub const MAX_CONFIG_BYTES: usize = 1024 * 1024;

/// Intentionally contains no server text, credential, URL or underlying error.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProbeError {
    InvalidCredential,
    ClientInitialization,
    Authentication,
    LockedOut,
    AuthenticationStopped,
    Connection,
    Timeout,
    Redirect,
    HttpStatus(u16),
    ResponseTooLarge,
    InvalidResponse,
    UnsupportedVersion,
    InvalidLimits,
    UnsupportedSetupVersion,
    UnsupportedReadVersion,
}

impl fmt::Display for ProbeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidCredential => f.write_str("The backend key is empty or contains invalid header characters."),
            Self::ClientInitialization => f.write_str("Could not initialize the local HTTP client."),
            Self::Authentication => f.write_str("Backend authentication failed. Check the key before reconnecting; no retry was made."),
            Self::LockedOut => f.write_str("Backend requests are rate limited or locked out. Stop and check the backend before reconnecting."),
            Self::AuthenticationStopped => f.write_str("Authentication probing has stopped after a rejected key or lockout. Reconfigure before reconnecting."),
            Self::Connection => f.write_str("Could not reach the local backend. From the project root run: uv run python -m backend.main"),
            Self::Timeout => f.write_str("The local backend did not reply in time."),
            Self::Redirect => f.write_str("The local backend returned a redirect, which was not followed."),
            Self::HttpStatus(status) => write!(f, "The local backend returned HTTP {status}. No retry was made."),
            Self::ResponseTooLarge => f.write_str("The backend response exceeded its size limit."),
            Self::InvalidResponse => f.write_str("The backend did not return a complete valid response."),
            Self::UnsupportedVersion => f.write_str("This client requires CLI API v1. Update the backend; no legacy submission fallback is available."),
            Self::UnsupportedReadVersion => f.write_str("This client supports read-only commands only for CLI API v0 or v1. Update the client before reconnecting."),
            Self::UnsupportedSetupVersion => f.write_str("This client can configure credentials only for CLI API v0 or v1. No credential was saved."),
            Self::InvalidLimits => f.write_str("The backend reported invalid input limits."),
        }
    }
}
impl std::error::Error for ProbeError {}

/// Why a run request failed. Only this carries backend text, and only for display.
#[derive(Debug, PartialEq, Eq)]
pub enum RunError {
    Transport(ProbeError),
    /// An error status with the backend's explanation, already escaped.
    Refused(u16, String),
    /// A reply that is not the requested run.
    InvalidRun,
}
impl From<ProbeError> for RunError {
    fn from(error: ProbeError) -> Self {
        Self::Transport(error)
    }
}
impl fmt::Display for RunError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Transport(error) => error.fmt(f),
            Self::Refused(_, explanation) => f.write_str(explanation),
            Self::InvalidRun => f.write_str("The backend's reply does not describe this run. Update the CLI and the backend together."),
        }
    }
}
impl std::error::Error for RunError {}

/// One validated origin and in-memory key per client. A fresh client is required
/// after authentication rejection. Command requests use fixed basic-run routes.
/// Debug output deliberately excludes the client/header containing the key.
pub struct ConfigClient {
    client: Client,
    origin: BackendOrigin,
    key: HeaderValue,
    authentication_stopped: bool,
}

impl fmt::Debug for ConfigClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ConfigClient")
            .field("origin", &self.origin)
            .field("key", &"[REDACTED]")
            .field("authentication_stopped", &self.authentication_stopped)
            .finish()
    }
}

impl ConfigClient {
    pub fn new(origin: BackendOrigin, key: &str) -> Result<Self, ProbeError> {
        Self::with_timeout(origin, key, REQUEST_TIMEOUT)
    }

    fn with_timeout(
        origin: BackendOrigin,
        key: &str,
        timeout: Duration,
    ) -> Result<Self, ProbeError> {
        if key.is_empty() || key.bytes().any(|byte| !(0x21..=0x7e).contains(&byte)) {
            return Err(ProbeError::InvalidCredential);
        }
        let mut key = HeaderValue::from_str(key).map_err(|_| ProbeError::InvalidCredential)?;
        key.set_sensitive(true);
        let client = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            // While a question blocks this thread, the backend closes idle connections
            // unnoticed, and the next request on one would be lost.
            .pool_max_idle_per_host(0)
            .timeout(timeout)
            .connect_timeout(Duration::from_secs(5).min(timeout))
            .build()
            .map_err(|_| ProbeError::ClientInitialization)?;
        Ok(Self {
            client,
            origin,
            key,
            authentication_stopped: false,
        })
    }

    /// Authenticate once per call; never retry internally. API0 is reported as
    /// unsupported, never treated as permission to use older mutation routes.
    pub async fn probe(&mut self) -> Result<BackendConfig, ProbeError> {
        let config = self.fetch_config().await?;
        if config.cli_api_version != REQUIRED_API_VERSION {
            return Err(ProbeError::UnsupportedVersion);
        }
        config
            .require_valid_limits()
            .map_err(|_| ProbeError::InvalidLimits)?;
        Ok(config)
    }

    /// Credential setup is read-only and also works with the current API0 backend.
    /// This never enables consultation mutation or legacy submission routes.
    pub async fn probe_for_setup(&mut self) -> Result<BackendConfig, ProbeError> {
        let config = self.fetch_config().await?;
        if config.cli_api_version > REQUIRED_API_VERSION {
            return Err(ProbeError::UnsupportedSetupVersion);
        }
        config
            .require_valid_limits()
            .map_err(|_| ProbeError::InvalidLimits)?;
        Ok(config)
    }

    /// Existing read-only endpoints are supported on API0 as well as API1.
    /// This must never be used as an execution-capability probe.
    pub async fn probe_for_read_only(&mut self) -> Result<BackendConfig, ProbeError> {
        let config = self.fetch_config().await?;
        if config.cli_api_version > REQUIRED_API_VERSION {
            return Err(ProbeError::UnsupportedReadVersion);
        }
        config
            .require_valid_limits()
            .map_err(|_| ProbeError::InvalidLimits)?;
        Ok(config)
    }

    /// Read summaries only; no arbitrary path, upload or mutation is exposed.
    pub async fn list_skills(&mut self) -> Result<crate::skills::SkillCatalog, ProbeError> {
        let body = self.fetch_body("/api/skills").await?;
        crate::skills::SkillCatalog::decode(&body).map_err(|_| ProbeError::InvalidResponse)
    }

    async fn fetch_config(&mut self) -> Result<BackendConfig, ProbeError> {
        let body = self.fetch_body("/api/config").await?;
        serde_json::from_slice(&body).map_err(|_| ProbeError::InvalidResponse)
    }

    async fn fetch_body(&mut self, path: &str) -> Result<Vec<u8>, ProbeError> {
        let (status, body) = self
            .request(reqwest::Method::GET, path, &[], None, MAX_CONFIG_BYTES)
            .await?;
        if !status.is_success() {
            return Err(ProbeError::HttpStatus(status.as_u16()));
        }
        Ok(body)
    }

    pub async fn basic_config(&mut self) -> Result<BackendConfig, ProbeError> {
        let config = self.probe_for_read_only().await?;
        if config.cli_basic_api_version != 1 {
            return Err(ProbeError::UnsupportedVersion);
        }
        Ok(config)
    }

    pub(crate) async fn basic_request(
        &mut self,
        method: reqwest::Method,
        run: Option<uuid::Uuid>,
        suffix: &str,
        query: &[(&str, &str)],
        body: Option<serde_json::Value>,
    ) -> Result<Vec<u8>, RunError> {
        let path = match run {
            Some(id) => format!("/api/basic-runs/{id}{suffix}"),
            None => "/api/basic-runs".to_owned(),
        };
        let (status, body) = self
            .request(method, &path, query, body, 32 * 1024 * 1024)
            .await?;
        if status.is_success() {
            return Ok(body);
        }
        let explanation = serde_json::from_slice::<serde_json::Value>(&body)
            .ok()
            .and_then(|body| body["detail"].as_str().map(terminal_text))
            // A service that echoes request headers must not put the key on screen.
            .filter(|text| !self.key.to_str().is_ok_and(|key| text.contains(key)))
            .unwrap_or_else(|| ProbeError::HttpStatus(status.as_u16()).to_string());
        Err(RunError::Refused(status.as_u16(), explanation))
    }

    async fn request(
        &mut self,
        method: reqwest::Method,
        path: &str,
        query: &[(&str, &str)],
        body: Option<serde_json::Value>,
        limit: usize,
    ) -> Result<(StatusCode, Vec<u8>), ProbeError> {
        if self.authentication_stopped {
            return Err(ProbeError::AuthenticationStopped);
        }
        let mut url = self.origin.as_url().clone();
        url.set_path(path);
        if !query.is_empty() {
            url.query_pairs_mut().extend_pairs(query.iter().copied());
        }
        let mut request = self
            .client
            .request(method, url)
            .header("X-API-Key", self.key.clone())
            .header("Accept", "application/json");
        if let Some(body) = body {
            request = request
                .header("Content-Type", "application/json")
                .body(body.to_string());
        }
        let mut response = request.send().await.map_err(classify_transport)?;
        let status = response.status();
        if status == StatusCode::UNAUTHORIZED || status == StatusCode::FORBIDDEN {
            self.authentication_stopped = true;
            return Err(ProbeError::Authentication);
        }
        if status == StatusCode::TOO_MANY_REQUESTS {
            self.authentication_stopped = true;
            return Err(ProbeError::LockedOut);
        }
        if status.is_redirection() {
            return Err(ProbeError::Redirect);
        }
        if response
            .content_length()
            .is_some_and(|size| size > limit as u64)
        {
            return Err(ProbeError::ResponseTooLarge);
        }
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(classify_transport)? {
            if chunk.len() > limit - body.len() {
                return Err(ProbeError::ResponseTooLarge);
            }
            body.extend_from_slice(&chunk);
        }
        Ok((status, body))
    }
}

fn classify_transport(error: reqwest::Error) -> ProbeError {
    if error.is_timeout() {
        ProbeError::Timeout
    } else if error.is_connect() {
        ProbeError::Connection
    } else {
        ProbeError::InvalidResponse
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn bounds_stalled_headers_and_body() {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::TcpListener,
        };
        for partial in ["", "HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n{"] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let origin =
                BackendOrigin::parse(&format!("http://{}", listener.local_addr().unwrap()))
                    .unwrap();
            let server = tokio::spawn(async move {
                let (mut stream, _) = listener.accept().await.unwrap();
                let mut request = Vec::new();
                while !request.ends_with(b"\r\n\r\n") {
                    let mut byte = [0];
                    stream.read_exact(&mut byte).await.unwrap();
                    request.push(byte[0]);
                }
                stream.write_all(partial.as_bytes()).await.unwrap();
                tokio::time::sleep(Duration::from_secs(5)).await;
            });
            let mut client =
                ConfigClient::with_timeout(origin, "synthetic-key", Duration::from_millis(100))
                    .unwrap();
            assert_eq!(client.probe().await.unwrap_err(), ProbeError::Timeout);
            server.abort();
            let _ = server.await;
        }
        assert!(REQUEST_TIMEOUT > Duration::from_secs(25));
    }
}
