"""Pretty-print a run's server-sent events from stdin (for scripts/demo.sh). Writes the run's thread to the file named
in argv[1], if given."""

import json
import sys

thread = ""
for line in sys.stdin:
    if not line.startswith("data: "):
        continue
    e = json.loads(line[6:])
    thread = e.get("thread", thread)
    if e["type"] == "step":
        d = e["detail"]
        what = d.get("category") or d.get("explanation") or d.get("proposal") or d.get("outcome") or d.get("status") or ""
        if d.get("proposal"):
            what = f"{d['proposal']}: {d.get('reason', '')}"
        if d.get("approval"):
            what = f"{d['approval']['decision']} by {d['approval']['by']}"
        print(f"  {e['node']:<9} {str(what)[:150]}", flush=True)
    elif e["type"] == "paused":
        r = e["request"]
        print(f"  PAUSED    waiting for a person: {r['action']} {r['container']}? ({r['reason']})", flush=True)
    elif e["type"] == "done":
        s = e["summary"]
        print(f"  {s['status'].upper()}  {s['outcome'] or ''}".rstrip(), flush=True)
    elif e["type"] == "error":
        print(f"  ERROR     {e['message']}", flush=True)
if len(sys.argv) > 1 and thread:
    open(sys.argv[1], "w").write(thread)
