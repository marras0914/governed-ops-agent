"""The HTTP API: start a run and follow it as it happens, look one up, and answer one that's waiting.

    POST /runs                          {"container": "demo-app"} or {"fixture": "deploy_missing_module"}
                                        -> server-sent events: step..., then paused or done (events.py)
    GET  /runs/{thread}                 the saved run (404 if there's none)
    POST /runs/{thread}/approval        {"decision": "approve"|"reject", "by": "...", "reason": "..."}
                                        -> server-sent events of the resumed run; 409 if it isn't waiting or was
                                        already answered (Telegram, the CLI and the API share one first-answer claim)
    GET  /health

Everything but /health needs `Authorization: Bearer <OPSAGENT_API_TOKEN>`: this API can approve writes. It listens on
localhost only by default, needs OPSAGENT_DB (approvals need checkpoints), and reaches live containers only through
the gateway (CORDON_URL).
"""

from __future__ import annotations

import hmac
import os
import re
import sys
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from . import runs
from .checkpoint import dsn, postgres_saver
from .events import Error, sse
from .explain import ModelExplainer, plain
from .graph import build_graph
from .state import Approval, Incident
from .tools.docker_read import FixtureReader

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


class RunRequest(BaseModel):
    container: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    fixture: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,64}$")
    started: str | None = Field(default=None, pattern=r"^[0-9A-Za-z:.+-]{1,40}$")
    model: bool = True  # False: the plain explanation, no model

    @model_validator(mode="after")
    def one_source(self):
        if (self.container is None) == (self.fixture is None):
            raise ValueError("give exactly one of container or fixture")
        return self


def events_response(events: Iterator, thread: str) -> StreamingResponse:
    def body():
        try:
            for e in events:
                yield sse(e)
        except Exception as e:  # the stream has started, so the failure is reported as an event, not a status
            yield sse(Error(thread=thread, message=f"{type(e).__name__}: {e}"))

    return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


def create_app(token: str) -> FastAPI:
    if len(token) < 24:
        raise ValueError("OPSAGENT_API_TOKEN must be at least 24 characters")
    app = FastAPI(title="governed-ops-agent", version="0.4", docs_url=None, redoc_url=None, openapi_url=None)

    def authorized(request: Request):
        header = request.headers.get("authorization", "")
        scheme, _, given = header.partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/runs", dependencies=[Depends(authorized)])
    def start(req: RunRequest):
        if req.fixture:
            path = FIXTURES / f"{req.fixture}.json"
            if not path.is_file():
                raise HTTPException(404, f"no fixture called {req.fixture}")
            reader = FixtureReader(path)
            import json

            incident = Incident.model_validate(json.loads(path.read_text(encoding="utf-8"))["incident"])
        else:
            gw = runs.gateway()
            if gw is None:
                raise HTTPException(503, "no gateway configured (CORDON_URL); live containers are only reached through it")
            from .tools.gateway import GatewayReader
            from .watch import live_incident

            reader = GatewayReader(gw)
            incident = live_incident(reader, req.container, reported="api")  # the watcher's key: one run per breakage
        from datetime import UTC, datetime

        incident.started = req.started or incident.started or datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ")
        explainer = ModelExplainer() if req.model else plain
        events = runs.triage(reader, incident, explainer, model=getattr(explainer, "name", "none"))
        return events_response(events, incident.thread_id)

    @app.get("/runs/{thread:path}", dependencies=[Depends(authorized)])
    def get_run(thread: str):
        with postgres_saver(dsn()) as cp:
            found = runs.saved(build_graph(runs.NoReader(), checkpointer=cp), thread)
        if found is None:
            raise HTTPException(404, f"no saved run called {thread}")
        return found

    @app.post("/runs/{thread:path}/approval", dependencies=[Depends(authorized)])
    def approve(thread: str, answer: Approval):
        try:
            events = runs.begin_answer(thread, answer)
        except LookupError as e:
            raise HTTPException(409, str(e)) from None
        return events_response(events, thread)

    return app


def serve(host: str, port: int) -> int:
    token = os.environ.get("OPSAGENT_API_TOKEN", "")
    if not token or not dsn():
        print("Set OPSAGENT_API_TOKEN (a long random secret, .env only) and OPSAGENT_DB to serve the API.", file=sys.stderr)
        return 2
    import uvicorn

    uvicorn.run(create_app(token), host=host, port=port, log_level="info")
    return 0
