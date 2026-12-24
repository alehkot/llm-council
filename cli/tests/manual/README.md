# Manual macOS checks

Both run from the repository root, bill nothing, and stop at the first failure.

## Whole consultations with the real binary

```sh
cargo build --manifest-path cli/Cargo.toml --locked
uv run python cli/tests/manual/check_council.py
```

Runs `council` on a real controlling terminal with the login Keychain, against a
disposable backend with fake models and every optional stage on. It covers `setup`, the
editor, refinement, every kind of field, a refused answer, consent to repeat a lost
call, leaving and returning, Ctrl-C, cancel, history, export, a backend killed during
model work and during a question, no terminal, a stopped backend, and a brainstorm with
and without its shortlist. It adds one Keychain entry, for the disposable backend's own
address, and removes it with its other files. The binary must be newer than its sources.

## Hidden key entry

```sh
cargo test --manifest-path cli/Cargo.toml --locked --tests
python cli/tests/manual/check_terminal.py
```

Links a small probe against the test-built library, without Keychain or backend, and
also runs on Linux. Twelve cases check that the key is read from the terminal and never
from stdin, is not echoed, that the exact terminal modes are restored, and that unread
input is discarded. Use `--deps-dir` for another Cargo target directory and `--rustc`
if Rust is not on PATH.

Terminal modes are restored after normal returns, errors and Ctrl-C. A process that is
killed (SIGTERM, SIGKILL) while the key is being typed cannot restore them.
