//! Real argument/file/stdin/editor preparation for `ask`.
//! No network, credentials, receipt writes or submission. The caller must
//! supply configuration obtained from the authenticated, intended backend origin.
//! The command verifies the advertised basic-run capability before invoking this.
use std::fmt;
use std::fs::OpenOptions;
use std::io::Read;

use crate::args::Ask;
use crate::config::BackendConfig;
use crate::input::{read_question, validate_question};
use crate::wire::{CreateRunRequest, Identifier, InteractionPolicy, RecoveryPolicy};

#[derive(Debug, PartialEq, Eq)]
pub enum InputError {
    UnsupportedBackend,
    InvalidLimits,
    ConflictingSources,
    MissingInput,
    EditorUnavailable,
    InvalidSkills,
    InvalidNegativePrompt,
    FileUnavailable,
    NotRegularFile,
    InvalidQuestion,
}
impl fmt::Display for InputError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::UnsupportedBackend => "This backend does not support consultations from the CLI. Update it.",
            Self::InvalidLimits => "The backend reported invalid input limits.",
            Self::ConflictingSources => "Give the question once: as text, with --file, or '-' for stdin.",
            Self::MissingInput => "Give a question, --file, or '-' for stdin.",
            Self::EditorUnavailable => "Your editor did not open or finish normally. Set EDITOR, or give the question as text, with --file, or '-' for stdin.",
            Self::InvalidSkills => "The --skill values are malformed, repeated, or more than the backend allows.",
            Self::InvalidNegativePrompt => "The --negative-prompt text is empty or longer than the backend allows.",
            Self::FileUnavailable => "The question file cannot be read.",
            Self::NotRegularFile => "The question file is not a regular file.",
            Self::InvalidQuestion => "The question is empty, longer than the backend allows, or not UTF-8 text.",
        })
    }
}

/// Read from process stdin only when the explicitly selected source is `-`, and
/// open the editor only when there is no source at all. Stdin waits for EOF; it is
/// never assumed to contain an answer to a later interactive prompt.
#[cfg(unix)]
pub fn prepare(
    ask: &Ask,
    config: &BackendConfig,
    non_interactive: bool,
) -> Result<CreateRunRequest, InputError> {
    struct ProcessStdin;
    impl Read for ProcessStdin {
        fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
            std::io::stdin().read(buffer)
        }
    }
    prepare_from(ask, config, non_interactive, &mut ProcessStdin, compose)
}

/// Write the question in the user's editor. Saving nothing abandons it.
#[cfg(unix)]
fn compose(max_chars: usize) -> Result<String, InputError> {
    let mut text = String::new();
    loop {
        text = crate::editor::edit(&text).map_err(|_| InputError::EditorUnavailable)?;
        match validate_question(&text, max_chars) {
            Ok(()) => return Ok(text),
            // Nothing else has this text yet, so a length limit must not discard it.
            Err(problem)
                if !crate::input::is_blank(&text)
                    && crate::prompt_terminal::confirm(&format!("{problem} Edit it again?")) => {}
            Err(_) => return Err(InputError::InvalidQuestion),
        }
    }
}

/// Same real file/argument adapter with an explicit reader for piped input/tests,
/// and no editor. Errors deliberately contain neither paths nor question contents.
pub fn prepare_with_stdin(
    ask: &Ask,
    config: &BackendConfig,
    non_interactive: bool,
    stdin: &mut impl Read,
) -> Result<CreateRunRequest, InputError> {
    prepare_from(ask, config, non_interactive, stdin, |_| {
        Err(InputError::EditorUnavailable)
    })
}

/// Capability, limits, source shape and options are checked before any input is
/// read, or written in the editor.
fn prepare_from(
    ask: &Ask,
    config: &BackendConfig,
    non_interactive: bool,
    stdin: &mut impl Read,
    compose: impl FnOnce(usize) -> Result<String, InputError>,
) -> Result<CreateRunRequest, InputError> {
    if config.cli_api_version != crate::config::REQUIRED_API_VERSION
        && config.cli_basic_api_version != 1
    {
        return Err(InputError::UnsupportedBackend);
    }
    config
        .require_valid_limits()
        .map_err(|_| InputError::InvalidLimits)?;
    // Ensure read_question can represent its byte bound before opening anything.
    config
        .prompt_max_chars
        .checked_mul(4)
        .and_then(|n| n.checked_add(1))
        .and_then(|n| u64::try_from(n).ok())
        .ok_or(InputError::InvalidLimits)?;
    if ask.question.is_some() && ask.file.is_some() {
        return Err(InputError::ConflictingSources);
    }
    if ask.question.is_none() && ask.file.is_none() && non_interactive {
        return Err(InputError::MissingInput);
    }
    if ask.negative_prompt.as_deref().is_some_and(|text| {
        crate::input::is_blank(text) || text.chars().count() > config.negative_prompt_max_chars
    }) {
        return Err(InputError::InvalidNegativePrompt);
    }
    if ask.skill_ids.len() > config.skills_max_selected {
        return Err(InputError::InvalidSkills);
    }
    let skills = ask
        .skill_ids
        .iter()
        .map(|id| Identifier::new(id.clone()).map_err(|_| InputError::InvalidSkills))
        .collect::<Result<Vec<_>, _>>()?;
    if skills
        .iter()
        .collect::<std::collections::HashSet<_>>()
        .len()
        != skills.len()
    {
        return Err(InputError::InvalidSkills);
    }
    let content = if let Some(path) = &ask.file {
        let mut options = OpenOptions::new();
        options.read(true);
        // A named pipe must not block at open before we can reject non-files.
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NONBLOCK);
        }
        #[cfg(not(unix))]
        if !std::fs::metadata(path)
            .map_err(|_| InputError::FileUnavailable)?
            .is_file()
        {
            return Err(InputError::NotRegularFile);
        }
        let file = options
            .open(path)
            .map_err(|_| InputError::FileUnavailable)?;
        if !file
            .metadata()
            .map_err(|_| InputError::FileUnavailable)?
            .is_file()
        {
            return Err(InputError::NotRegularFile);
        }
        read_question(file, config.prompt_max_chars).map_err(|_| InputError::InvalidQuestion)?
    } else {
        match ask.question.as_deref() {
            Some("-") => read_question(stdin, config.prompt_max_chars)
                .map_err(|_| InputError::InvalidQuestion)?,
            Some(text) => {
                validate_question(text, config.prompt_max_chars)
                    .map_err(|_| InputError::InvalidQuestion)?;
                text.to_owned()
            }
            None => compose(config.prompt_max_chars)?,
        }
    };
    Ok(CreateRunRequest {
        content,
        negative_prompt: ask.negative_prompt.clone(),
        skill_ids: skills,
        refine: ask.refine,
        brainstorm_rounds: ask.brainstorm.unwrap_or(0),
        skip_shortlist: ask.no_shortlist,
        interaction_policy: InteractionPolicy::Persistent,
        recovery_policy: RecoveryPolicy::ExplicitRetry,
    })
}
