"""Call one gateway tool and print the full error chain. For debugging the gateway connection on the staging box:
    docker compose run --rm --entrypoint python agent scripts/gateway-probe.py list_containers '{}'
"""

import asyncio
import json
import sys
import traceback

from opsagent.tools.gateway import Gateway

tool = sys.argv[1] if len(sys.argv) > 1 else "list_containers"
args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
gw = Gateway()
try:
    print(json.dumps(asyncio.run(gw._call(tool, args, 20)), indent=2)[:1500])
except BaseException as e:  # show what's inside an ExceptionGroup
    for sub in getattr(e, "exceptions", [e]):
        traceback.print_exception(sub, limit=4)
