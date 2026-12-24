"""End-to-end check of the real council binary on macOS.

Uses a real controlling terminal and the login Keychain, and a disposable backend
with fake models. Nothing is billed. It adds one Keychain entry, for the disposable
backend's own origin, and removes it again.

    cargo build --manifest-path cli/Cargo.toml --locked
    uv run python cli/tests/manual/check_council.py
"""

import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import tempfile
import termios
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
COUNCIL = REPO / "cli/target/debug/council"
KEY = "synthetic-cli-integration"
TIMEOUT = 30


class Session:
    """One council command whose controlling terminal is ours."""

    def __init__(self, *args: str, stdin: bytes | None = None, editor: str = "false"):
        self.master, slave = pty.openpty()
        self.stdout, self.stderr = tempfile.TemporaryFile(), tempfile.TemporaryFile()

        def controlling_terminal() -> None:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

        self.process = subprocess.Popen(
            [COUNCIL, "--backend-url", origin, *args],
            stdin=slave if stdin is None else subprocess.PIPE,
            stdout=self.stdout,
            stderr=self.stderr,
            env={**os.environ, "HOME": str(home), "VISUAL": "", "EDITOR": editor},
            preexec_fn=controlling_terminal,
            pass_fds=(slave,),
        )
        os.close(slave)
        if stdin is not None:
            self.process.stdin.write(stdin)
            self.process.stdin.close()
        self.unread = self.screen = ""

    def read(self) -> None:
        if select.select([self.master], [], [], 0.05)[0]:
            shown = os.read(self.master, 65536).decode(errors="replace")
            self.unread += shown.replace("\r\n", "\n")
            self.screen += shown

    def expect(self, text: str) -> str:
        """Wait until the terminal shows `text`; return everything before it."""
        deadline = time.monotonic() + TIMEOUT
        while text not in self.unread:
            assert time.monotonic() < deadline, f"no {text!r} in {self.unread!r}"
            self.read()
        before, _, self.unread = self.unread.partition(text)
        return before

    def send(self, line: str) -> None:
        os.write(self.master, line.encode() + b"\n")

    def key(self, control: bytes) -> None:
        os.write(self.master, control)

    def finish(self, code: int) -> tuple[str, str]:
        deadline = time.monotonic() + TIMEOUT
        while self.process.poll() is None:
            # macOS keeps an exiting process until its terminal output is read.
            assert time.monotonic() < deadline, f"still running after {self.unread!r}"
            self.read()
        returned = self.process.returncode
        texts = []
        for stream in (self.stdout, self.stderr):
            stream.seek(0)
            texts.append(stream.read().decode())
        os.close(self.master)
        assert returned == code, (returned, texts, self.unread)
        assert KEY not in "".join(texts) + self.screen, "the key was shown"
        return texts[0], texts[1]


def run_id(stderr: str) -> str:
    return re.search(r"^Run (\S+)$", stderr, re.M)[1]


def passed(name: str) -> None:
    print(f"PASS {name}")


assert COUNCIL.exists(), "Build the binary first"
sources = [*(REPO / "cli/src").glob("*.rs"), REPO / "cli/Cargo.lock"]
assert COUNCIL.stat().st_mtime >= max(path.stat().st_mtime for path in sources), (
    "The binary is older than its sources; build it again"
)
# Receipts go to a private home; the Keychain is still found through Library.
home = Path(tempfile.mkdtemp(prefix="acceptance-home-", dir=REPO / "cli/target"))
(home / "Library").symlink_to(Path.home() / "Library")


def serve(port: int) -> tuple[subprocess.Popen, int]:
    server = subprocess.Popen(
        ["uv", "run", "python", "tests/fixtures/serve_basic_runs.py"]
        + [str(home / "data"), str(port)],
        cwd=REPO,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    return server, int(server.stdout.readline())


def crash() -> None:
    os.killpg(backend.pid, signal.SIGKILL)
    backend.wait()


backend, port = serve(0)
origin = f"http://127.0.0.1:{port}"
try:
    Session("history").finish(2)
    setup = Session("setup")
    setup.expect("hidden): ")
    setup.send(KEY)
    out, _ = setup.finish(0)
    assert "saved in macOS Keychain" in out, out
    passed("setup stores the key in the Keychain without showing it")

    ask = Session("ask", "--refine", editor="printf 'Which oven?\\n' >")
    form = ask.expect("leave: ")
    assert "Suggested question" in form and "Which budget?" in form, form
    ask.send("anwser")
    ask.expect("leave: ")
    ask.send("answer")
    ask.expect("Number: ")
    ask.send("")
    ask.expect("/edit to use your editor: ")
    ask.send("/edit")
    ask.expect("/edit to use your editor: ")
    ask.send("")
    ask.expect("/edit to use your editor: ")
    ask.send("")
    ask.expect("Configure Response Style")
    ask.expect("leave: ")
    ask.send("answer")
    ask.expect("Number: ")
    ask.send("9")
    ask.expect("try again")
    ask.expect("Number: ")
    ask.send("7")
    ask.expect("Number: ")
    ask.send("")
    ask.expect("Number: ")
    ask.send("/omit")
    for excluded in ("1,2", ""):
        ask.expect("Review Initial Responses")
        ask.expect("leave: ")
        ask.send("answer")
        ask.expect("or none: ")
        ask.send(excluded)
        ask.expect("/edit to use your editor: ")
        ask.send("x" * 300)
        ask.expect("Too long for one line")
        ask.expect("/edit to use your editor: ")
        ask.send("Затраты")
    ask.expect("Synthesis Preferences")
    ask.expect("leave: ")
    ask.send("skip")
    out, err = ask.finish(0)
    assert out == "Final answer\n", out
    assert "Keep at least one answer" in err, err
    assert "Answers: 2 of 2" in err and err.count("Accepted") == 4, err
    first = run_id(err)
    passed("ask: editor, refinement, every kind of field, a refused answer")

    shown, _ = Session("show", first, "--stage", "all").finish(0)
    for text in ("# Answers", "# Critiques", "# Revisions", "test/b (Response B)"):
        assert text in shown, shown
    report = home / "report.md"
    Session("export", first, "--output", str(report)).finish(0)
    assert "Which oven?" in report.read_text() and "Затраты" in report.read_text()
    Session("export", first, "--output", str(report)).finish(1)
    assert "ovens" in Session("skills").finish(0)[0]
    passed("show, export without overwriting, skills")

    def brainstorm(*options: str) -> tuple[str, str]:
        ask = Session("ask", "--brainstorm", *options, "Which oven?")
        ask.expect("Configure Response Style")
        ask.expect("leave: ")
        ask.send("skip")
        out, err = ask.finish(0)
        assert "Peer reviews" not in err, err
        return out, Session("show", run_id(err), "--stage", "ideas").finish(0)[0]

    out, shown = brainstorm()
    assert out == "Final answer\n", out
    assert "# Shortlist\n\n1. Sell dough (idea 2)" in shown, shown
    out, shown = brainstorm("--no-shortlist")  # This write-up forgot every idea.
    assert "### 1. Share an oven" in out and "### 2. Sell dough" in out, out
    assert "# Shortlist\n\nSkipped" in shown, shown
    passed("ask --brainstorm: the best ideas, or all with --no-shortlist")

    ask = Session("ask", "Fail once")
    ask.expect("leave: ")
    ask.send("skip")
    ask.expect("Type yes or no: ")
    ask.send("no")
    out, err = ask.finish(3)
    assert out == "" and "may already have been billed" in err and "--revision" in err
    second = run_id(err)
    again = Session("resume", second)
    again.expect("Type yes or no: ")
    again.send("yes")
    again.expect("Review Initial Responses")
    again.expect("leave: ")
    again.key(b"\x03")  # Ctrl-C
    out, err = again.finish(130)
    assert out == "" and f"resume {second}" in err, (out, err)
    again = Session("resume", second)
    again.expect("leave: ")
    again.send("leave")
    again.finish(3)
    again = Session("resume", second)
    again.expect("leave: ")
    again.key(b"\x04")  # End of input
    again.finish(3)
    again = Session("--json", "resume", second)
    for _ in range(2):
        again.expect("leave: ")
        again.send("skip")
    out, _ = again.finish(0)
    assert json.loads(out)["lifecycle"] == "complete"
    passed("consent before sending a lost call again, leaving and coming back")

    ask = Session("ask", "-", stdin="Hold it, вопрос\n".encode())
    ask.expect("leave: ")
    ask.send("skip")
    time.sleep(1)  # The members are busy for 2 seconds.
    started = time.monotonic()
    ask.key(b"\x03")
    out, err = ask.finish(130)
    assert out == "" and time.monotonic() - started < 1, (out, err)
    third = run_id(err)
    Session("--non-interactive", "resume", third).finish(3)
    Session("cancel", third).finish(0)
    Session("resume", third).finish(1)
    history, _ = Session("history").finish(0)
    assert f"{third} Cancelled" in history and "Hold it, вопрос" in history, history
    passed("piped question, Ctrl-C during model work, cancel, history")

    ask = Session("ask", "Hold on through two crashes")
    ask.expect("leave: ")
    ask.send("skip")
    time.sleep(1)  # One member has answered and the other is busy.
    crash()
    backend, port = serve(port)
    ask.expect("Type yes or no: ")
    ask.send("yes")
    ask.expect("Review Initial Responses")
    ask.expect("leave: ")
    crash()
    ask.send("answer")
    ask.expect("or none: ")
    ask.send("")
    ask.expect("/edit to use your editor: ")
    ask.send("Typed while the backend was down")
    backend, port = serve(port)
    ask.expect("Synthesis Preferences")
    ask.expect("leave: ")
    ask.send("skip")
    out, err = ask.finish(0)
    assert out == "Final answer\n", (out, err)
    assert "Answers: 1 of 2" in err and "reply to stage1:test/a was saved" in err, err
    report = home / "crashes.md"
    Session("export", run_id(err), "--output", str(report)).finish(0)
    assert "Typed while the backend was down" in report.read_text()
    passed("backend killed during model work, and while a question was open")

    alone = subprocess.run(
        [COUNCIL, "--backend-url", origin, "ask", "Nobody can answer"],
        env={**os.environ, "HOME": str(home)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        start_new_session=True,
        timeout=TIMEOUT,
    )
    assert (alone.returncode, alone.stdout) == (3, b""), alone
    passed("without a terminal the question stays open")

    backend.stdin.close()
    backend.wait(timeout=TIMEOUT)
    _, err = Session("history").finish(1)
    assert "uv run python -m backend.main" in err, err
    passed("a stopped backend is explained")
finally:
    subprocess.run(
        ["security", "delete-generic-password"]
        + ["-s", "org.llm-council.cli.backend", "-a", origin],
        capture_output=True,
    )
    if backend.poll() is None:
        backend.stdin.close()
        try:
            backend.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            backend.send_signal(signal.SIGTERM)
    (home / "Library").unlink()
    shutil.rmtree(home)
