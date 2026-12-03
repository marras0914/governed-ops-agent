"""A throwaway app on the staging box for the agent to work on. Never anything real.

    demo.py good    -> demo-app runs the good image (a tiny web server on 127.0.0.1:8099)
    demo.py broken  -> "deploys" a broken image over it, labeled with the image it replaced, like a real deploy;
                       it crash-loops with "Cannot find module", the same shape as the hub's November incident
    demo.py remove  -> removes the container and both images

It needs the Docker socket, so it runs in the opt-in `demo` compose service, never in `agent` or `bot`:
    docker compose run --rm demo broken
"""

import io
import sys

import docker
from docker.errors import ImageNotFound, NotFound

NAME = "demo-app"
GOOD, BROKEN = "demo-app:previous", "demo-app:broken"
PREVIOUS_LABEL = "opsagent.previous-image"

DOCKERFILES = {
    GOOD: """FROM busybox:1.36
RUN mkdir -p /www && echo "demo-app: ok" > /www/index.html
CMD ["httpd", "-f", "-p", "8080", "-h", "/www"]
""",
    BROKEN: """FROM busybox:1.36
CMD ["sh", "-c", "echo \\"Error: Cannot find module '/app/server.js'\\"; echo 'Require stack:'; echo '- /app/main.js'; exit 1"]
""",
}


def build(client):
    for tag, dockerfile in DOCKERFILES.items():
        client.images.build(fileobj=io.BytesIO(dockerfile.encode()), tag=tag, rm=True)


def remove_container(client):
    try:
        client.containers.get(NAME).remove(force=True)
    except NotFound:
        pass


def run(client, image, labels=None):
    remove_container(client)
    client.containers.run(
        image, name=NAME, detach=True, restart_policy={"Name": "always"},
        ports={"8080/tcp": ("127.0.0.1", 8099)}, environment={"GREETING": "hello"}, labels=labels or {},
    )


def main(kind: str) -> str:
    client = docker.from_env()
    if kind == "good":
        build(client)
        run(client, GOOD)
        return "demo-app running the good image"
    if kind == "broken":
        build(client)
        run(client, BROKEN, {PREVIOUS_LABEL: GOOD})
        return "demo-app deployed with the broken image (it will crash-loop)"
    if kind == "remove":
        remove_container(client)
        for tag in DOCKERFILES:
            try:
                client.images.remove(tag)
            except ImageNotFound:
                pass
        return "demo-app removed"
    raise SystemExit("usage: demo.py good|broken|remove")


if __name__ == "__main__":
    print(main(sys.argv[1] if len(sys.argv) > 1 else ""))
