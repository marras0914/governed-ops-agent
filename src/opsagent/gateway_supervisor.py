"""The gateway container's entrypoint: runs Cordon, and exits when one of its tool servers dies, so Docker restarts it.

Cordon launches each tool server (docker-ops, the read-only host's, pm2-ops) as a child over stdio. If one exits, Cordon
logs "upstream 'NAME' disconnected" and carries on without it, forever: its tools just become unknown, and that host
goes unwatched while the gateway still looks healthy. This passes Cordon's output through unchanged and, on that line,
stops Cordon and exits 1; `restart: unless-stopped` then brings the whole gateway back with every server.

Only once the gateway has been up a while (SETTLE): a server that dies right at start (a config mistake) would
otherwise restart the gateway in a loop and take the healthy hosts down with it. That one is left as it is, logged.

    python -m opsagent.gateway_supervisor cordon start --config /app/deploy/cordon.config.js
"""

from __future__ import annotations

import re
import signal
import subprocess
import sys
import time
from typing import Callable, TextIO

DISCONNECT = re.compile(r"upstream '([^']+)' disconnected")
SETTLE = 300  # seconds up before a lost tool server restarts the gateway
STOP_WAIT = 10  # seconds Cordon gets to stop before it's killed


def supervise(cmd: list[str], out: TextIO = sys.stdout, clock: Callable[[], float] = time.monotonic,
              settle: float = SETTLE) -> int:
    started = clock()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    stopping = False

    def forward(sig, _frame):  # docker stop: pass it on, and don't treat the disconnects that follow as a failure
        nonlocal stopping
        stopping = True
        p.send_signal(sig)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        return _follow(p, out, clock, started, settle, lambda: stopping)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _follow(p: subprocess.Popen, out: TextIO, clock: Callable[[], float], started: float, settle: float,
            stopping: Callable[[], bool]) -> int:
    def say(line: str) -> None:
        out.write(line)
        out.flush()

    for line in p.stdout:
        say(line)
        m = DISCONNECT.search(line)
        if not m or stopping():
            continue
        if clock() - started < settle:
            say(f"gateway: tool server '{m[1]}' stopped during start-up; not restarting (that would loop)\n")
            continue
        say(f"gateway: tool server '{m[1]}' stopped and Cordon won't restart it; exiting so Docker restarts the gateway\n")
        p.terminate()
        try:
            p.wait(STOP_WAIT)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        return 1
    return p.wait()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("usage: python -m opsagent.gateway_supervisor COMMAND [ARGS...]")
    sys.exit(supervise(sys.argv[1:]))
