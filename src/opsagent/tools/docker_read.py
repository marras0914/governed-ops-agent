"""Read-only container facts. Nothing here can change a container.

Two readers with the same shape: FixtureReader replays a recorded incident (tests, demos), DockerReader asks a real
Docker engine (DOCKER_HOST, e.g. ssh://staging) through the SDK and only calls inspect and logs.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from ..state import ContainerFacts

LOG_LINES = 50
PREVIOUS_LABEL = "opsagent.previous-image"


class ContainerReader(Protocol):
    def inspect(self, name: str) -> ContainerFacts: ...


class FixtureReader:
    """Replays facts from a fixture: {"incident": {...}, "facts": {...}, "expect": {...}}."""

    def __init__(self, fixture: dict | str | Path):
        data = fixture if isinstance(fixture, dict) else json.loads(Path(fixture).read_text(encoding="utf-8"))
        self.facts = ContainerFacts.model_validate(data["facts"])

    def inspect(self, name: str) -> ContainerFacts:
        return self.facts


class DockerReader:
    """A real engine, read-only: containers.get (inspect) and logs. Never start, stop, restart or exec."""

    def __init__(self, client=None):
        if client is None:
            import docker  # imported here so tests and fixtures don't need a Docker engine

            client = docker.from_env()
        self.client = client

    def inspect(self, name: str) -> ContainerFacts:
        from docker.errors import NotFound

        now = datetime.now(UTC)
        try:
            c = self.client.containers.get(name)
        except NotFound:
            return ContainerFacts(exists=False, observed_at=now)
        a = c.attrs
        st = a.get("State", {})
        raw = c.logs(tail=LOG_LINES, timestamps=False).decode("utf-8", "replace").splitlines()
        repo, commit = source_labels(a.get("Config", {}).get("Labels") or {})
        return ContainerFacts(
            status=st.get("Status", ""),
            exit_code=st.get("ExitCode"),
            restart_count=a.get("RestartCount", 0),
            health=(st.get("Health") or {}).get("Status", "none"),
            oom_killed=bool(st.get("OOMKilled")),
            image=a.get("Config", {}).get("Image", ""),
            # The deploy records what it replaced in a label; without one, there's nothing to roll back to.
            previous_image=(a.get("Config", {}).get("Labels") or {}).get(PREVIOUS_LABEL) or None,
            created_at=_ts(a.get("Created")),
            observed_at=now,
            logs=raw[-LOG_LINES:],
            source_repo=repo,
            source_commit=commit,
        )


# Labels that say where an image was built from, most specific first: the OCI standard, then Azure Pipelines' own.
REPO_LABELS = ("org.opencontainers.image.source", "com.azure.dev.image.build.repository.uri")
COMMIT_LABELS = ("org.opencontainers.image.revision", "com.azure.dev.image.build.sourceversion")
COMMIT = re.compile(r"^[0-9a-f]{7,64}$")


def source_labels(labels: dict) -> tuple[str, str]:
    """(repository URL, commit) from an image's labels; "" for either that's missing or doesn't look right. Only these
    two are read: other labels can carry anything. A user name or password in the URL is dropped."""
    repo = next((str(labels[k]).strip() for k in REPO_LABELS if labels.get(k)), "")
    parts = urlsplit(repo)
    host = parts.netloc.rpartition("@")[2]  # without user:password@
    repo = urlunsplit((parts.scheme, host, parts.path, "", "")) if parts.scheme in ("https", "http") and host else ""
    commit = next((str(labels[k]).strip().lower() for k in COMMIT_LABELS if labels.get(k)), "")
    return repo, commit if COMMIT.match(commit) else ""


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    # Docker gives nanoseconds ("2026-11-25T17:51:12.123456789Z"); Python takes microseconds.
    head, _, frac = value.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{head}.{(frac + '000000')[:6]}+00:00" if frac else f"{head}+00:00")
