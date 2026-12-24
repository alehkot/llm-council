"""Disposable authenticated backend with fake models, for the Rust CLI's tests.

Every optional stage is on. A question containing "Fail once" loses one member's
first answer, and one containing "Hold" keeps that member busy for 2 seconds. With a
data directory and a port as arguments, it can be killed and started again.
"""

import asyncio
import os
import socket
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["API_AUTH_KEY"] = "synthetic-cli-integration"

import uvicorn
from test_basic_runs import FakeCouncil

from backend import basic_runs, storage
from backend.main import app


class Fixture(FakeCouncil):
    failed = False

    async def provider(
        self, model: str, messages: Any, *args: Any, **options: Any
    ) -> dict[str, Any]:
        if model == "test/a" and options.get("trace_stage") == "stage1":
            if "Hold" in str(messages):
                await asyncio.sleep(2)
            if "Fail once" in str(messages) and not self.failed:
                self.failed = True
                raise RuntimeError("synthetic failure")
        return await super().provider(model, messages, *args, **options)


fixture = Fixture()
fixture.setUp()
fixture.use_every_stage()
data, port = sys.argv[1:] or (None, "0")
if data:
    fixture.replace(storage, "DATA_DIR", f"{data}/conversations")


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await basic_runs.shutdown()


app.router.lifespan_context = lifespan
server = uvicorn.Server(uvicorn.Config(app, log_level="error"))


def stop_at_stdin_eof():
    # The test's stdin pipe closes when it finishes or dies. Killing `uv run`
    # alone would leave this process running with the test's stderr open.
    while os.read(0, 1024):
        pass
    server.should_exit = True


threading.Thread(target=stop_at_stdin_eof, daemon=True).start()
# Already listening when the port is printed: connections then wait for uvicorn instead
# of being refused (Linux) or dropped (macOS) while it starts.
sock = socket.create_server(("127.0.0.1", int(port)))
print(sock.getsockname()[1], flush=True)
try:
    server.run(sockets=[sock])
finally:
    fixture.doCleanups()
