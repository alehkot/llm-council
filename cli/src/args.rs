use std::path::PathBuf;

use clap::{Args, ColorChoice, Parser, Subcommand, ValueEnum};
use uuid::Uuid;

use crate::config::BackendOrigin;

/// Local LLM Council client with durable consultations.
#[derive(Debug, Parser)]
#[command(name = "council", version, color = ColorChoice::Never)]
pub struct Cli {
    /// Local backend origin. Credentials must never be supplied in the URL.
    #[arg(long, global = true, default_value = "http://127.0.0.1:8001")]
    pub backend_url: String,
    /// Emit a single structured result on stdout.
    #[arg(long, global = true)]
    pub json: bool,
    /// Never ask terminal questions or launch an editor.
    #[arg(long, global = true)]
    pub non_interactive: bool,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Debug, Subcommand)]
pub enum Command {
    /// Verify backend authentication and store its key in macOS Keychain.
    Setup,
    /// Ask the council and follow the consultation to its final answer.
    Ask(Ask),
    /// Continue a consultation: reattach, answer its question, or show its result.
    Resume { run: Uuid },
    /// Print the saved final answer, or what the council said on the way to it.
    Show {
        run: Uuid,
        /// Print this stage instead of the final answer.
        #[arg(long, value_enum)]
        stage: Option<Stage>,
    },
    /// List saved consultations.
    History,
    /// Export a saved consultation as Markdown.
    Export {
        run: Uuid,
        /// New file to write; an existing one is never overwritten.
        #[arg(long)]
        output: PathBuf,
    },
    /// Cancel only the named consultation.
    Cancel { run: Uuid },
    /// Send model calls with an unknown outcome again (may incur another charge).
    Retry {
        run: Uuid,
        /// Names the exact calls; printed when a consultation needs this consent.
        #[arg(long)]
        revision: String,
    },
    /// List installed skills using the saved backend credential (read-only).
    Skills,
}

#[derive(Debug, Args)]
pub struct Ask {
    /// Question text, or '-' for UTF-8 stdin. Without it, or --file, your editor opens.
    #[arg(conflicts_with = "file")]
    pub question: Option<String>,
    /// UTF-8 question file; cannot be combined with a positional question.
    #[arg(long)]
    pub file: Option<PathBuf>,
    /// Improve the question with a model first; you approve the wording.
    #[arg(long)]
    pub refine: bool,
    /// Concerns the critique stage should check. Needs negative mode on the backend.
    #[arg(long)]
    pub negative_prompt: Option<String>,
    /// Collect many ideas instead of one answer: rounds of new ideas from every
    /// member, which the chairman grooms, then its shortlist of the best five. 1 to
    /// 5 rounds; 2 if you give no number. A round with almost nothing new is the last.
    #[arg(
        long,
        value_name = "ROUNDS",
        num_args = 0..=1,
        require_equals = true,
        default_missing_value = "2",
        value_parser = clap::value_parser!(u8).range(1..=5),
        conflicts_with = "negative_prompt"
    )]
    pub brainstorm: Option<u8>,
    /// Return every idea of a brainstorm instead of the chairman's best five.
    #[arg(long, requires = "brainstorm", conflicts_with = "negative_prompt")]
    pub no_shortlist: bool,
    /// Installed skill to use (see 'council skills'); repeat for several.
    #[arg(long = "skill")]
    pub skill_ids: Vec<String>,
    /// Submit and return at once; continue later with 'council resume'.
    #[arg(long)]
    pub detach: bool,
}

#[derive(Clone, Copy, Debug, ValueEnum)]
pub enum Stage {
    Answers,
    Reviews,
    Negative,
    Deliberation,
    /// A brainstorm's groomed ideas and the chairman's shortlist.
    Ideas,
    All,
}

impl Cli {
    /// Validation is separate from clap to avoid echoing a credential-bearing URL
    /// in clap's value-parser diagnostics.
    pub fn validate(&self) -> Result<BackendOrigin, &'static str> {
        let origin = BackendOrigin::parse(&self.backend_url)?;
        if let Command::Ask(ask) = &self.command {
            if self.non_interactive && ask.question.is_none() && ask.file.is_none() {
                return Err("Non-interactive ask requires a question, --file, or '-' for stdin.");
            }
            if ask.question.as_deref().is_some_and(crate::input::is_blank) {
                return Err("Question cannot be empty.");
            }
        }
        Ok(origin)
    }
}
