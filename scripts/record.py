"""Record a command's output with timing, as an asciinema v2 cast (for the demo recording):

    python3 scripts/record.py demo.cast bash scripts/demo.sh

Standard library only. The command runs without a terminal, so tools print plain lines (no progress animations)."""

import json
import os
import subprocess
import sys
import time

out, cmd = sys.argv[1], sys.argv[2:]
env = {**os.environ, "COMPOSE_ANSI": "never", "COMPOSE_PROGRESS": "plain", "PYTHONUNBUFFERED": "1"}
start = time.time()
p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
events = []
while chunk := os.read(p.stdout.fileno(), 4096):
    text = chunk.decode("utf-8", "replace")
    events.append([round(time.time() - start, 3), "o", text])
    sys.stdout.write(text)
    sys.stdout.flush()
p.wait()
with open(out, "w", encoding="utf-8") as f:
    f.write(json.dumps({"version": 2, "width": 112, "height": 30, "timestamp": int(start),
                        "title": "governed-ops-agent: pause, restart, resume"}) + "\n")
    for e in events:
        f.write(json.dumps(e) + "\n")
sys.exit(p.returncode)
