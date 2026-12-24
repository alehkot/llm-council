//! Compose longer text in the user's own editor, through a private temporary file.
use std::{
    fs::{self, DirBuilder, OpenOptions},
    io::{self, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::PathBuf,
    process::{Command, Stdio},
    time::{SystemTime, UNIX_EPOCH},
};

use crate::signals::SignalGuard;

/// Open $VISUAL, $EDITOR or vi on `initial` and return what was saved, without
/// the trailing newline editors add. It uses the controlling terminal, because
/// stdin and stdout may be pipes.
pub fn edit(initial: &str) -> io::Result<String> {
    let editor = ["VISUAL", "EDITOR"]
        .into_iter()
        .filter_map(|name| std::env::var(name).ok())
        .find(|value| !value.trim().is_empty())
        .unwrap_or_else(|| "vi".to_owned());
    run(&editor, initial, || {
        let terminal = OpenOptions::new().read(true).write(true).open("/dev/tty")?;
        Ok(terminal.into())
    })
}

/// A directory, so backup and swap files are private and removed too.
struct Draft(PathBuf);
impl Drop for Draft {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn run(
    editor: &str,
    initial: &str,
    terminal: impl Fn() -> io::Result<Stdio>,
) -> io::Result<String> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?;
    let name = format!("council-{}-{}", std::process::id(), now.as_nanos());
    let directory = std::env::temp_dir().join(name);
    DirBuilder::new().mode(0o700).create(&directory)?;
    let draft = Draft(directory);
    let path = draft.0.join("draft.md");
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)?
        .write_all(initial.as_bytes())?;
    // While the editor is open, Ctrl-C belongs to it.
    let _signals = SignalGuard::install()?;
    // Like git, let the setting hold arguments: EDITOR="code --wait".
    let status = Command::new("/bin/sh")
        .args(["-c", &format!("{editor} \"$1\""), "sh"])
        .arg(&path)
        .stdin(terminal()?)
        .stdout(terminal()?)
        .stderr(terminal()?)
        .status()?;
    if !status.success() {
        return Err(io::Error::other("The editor did not finish normally"));
    }
    Ok(fs::read_to_string(&path)?.trim_end().to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn returns_saved_text_and_leaves_no_draft_behind() {
        let seen = std::env::temp_dir().join(format!("council-editor-{}", std::process::id()));
        let editor = format!(
            "edit() {{ printf '%s' \"$1\" > '{}'; printf ' and more\\n' >> \"$1\"; }}; edit",
            seen.display()
        );
        let text = run(&editor, "Черновик", || Ok(Stdio::null())).unwrap();
        assert_eq!(text, "Черновик and more");
        let draft = PathBuf::from(fs::read_to_string(&seen).unwrap());
        fs::remove_file(&seen).unwrap();
        assert!(draft.ends_with("draft.md"));
        assert!(!draft.parent().unwrap().exists());
        assert!(run("false", "Draft", || Ok(Stdio::null())).is_err());
    }
}
