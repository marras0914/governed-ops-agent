"""The Teams bot's way in: an Azure Relay hybrid connection, held open from this box, so nothing here listens.

Azure Bot Service posts each activity to the hybrid connection's public address
(https://<namespace>.servicebus.windows.net/<path>/api/messages). The relay passes it down the websocket this
listener opened (wss://<namespace>.servicebus.windows.net/$hc/<path>?sb-hc-action=listen), as a "request" message
on that control channel; small bodies follow it as one binary frame, larger requests come over a separate
rendezvous websocket whose address the request message gives. The answer goes back as a "response" message, then
its body. The listener's SAS token (a Listen-only rule) is renewed on the open connection before it expires.

Only POST /api/messages reaches the bot (notify/teamsbot.py checks the Microsoft token on it); anything else is 404,
bodies over 256 KB are 413. The log says method, path and status: never a header, a body or the key.

Settings: AZURE_RELAY_NAMESPACE (the namespace name, or its full host), AZURE_RELAY_PATH (the hybrid connection),
AZURE_RELAY_KEY_NAME and AZURE_RELAY_KEY (the Listen rule; the key is a secret, .env only).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import uuid
from typing import Awaitable, Callable

MAX_BODY = 256 * 1024
TOKEN_TTL = 3600
RENEW_BEFORE = 600
SETTINGS = ("AZURE_RELAY_NAMESPACE", "AZURE_RELAY_PATH", "AZURE_RELAY_KEY_NAME", "AZURE_RELAY_KEY")
REASONS = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
           413: "Payload Too Large", 500: "Internal Server Error", 503: "Service Unavailable"}

Handle = Callable[[str, str, dict, bytes], tuple[int, bytes]]


def relay_host(namespace: str) -> str:
    ns = namespace.strip().lower()
    return ns if "." in ns else f"{ns}.servicebus.windows.net"


def sas_token(host: str, path: str, key_name: str, key: str, ttl: int = TOKEN_TTL, now: float | None = None) -> str:
    """A Shared Access Signature for the hybrid connection: HMAC-SHA256 over the encoded resource URI and expiry."""
    uri = urllib.parse.quote(f"http://{host}/{path}", safe="")
    expiry = str(int((time.time() if now is None else now) + ttl))
    sig = base64.b64encode(hmac.new(key.encode(), f"{uri}\n{expiry}".encode(), hashlib.sha256).digest()).decode()
    return f"SharedAccessSignature sr={uri}&sig={urllib.parse.quote(sig, safe='')}&se={expiry}&skn={key_name}"


def missing_settings() -> list[str]:
    return [n for n in SETTINGS if not os.environ.get(n, "").strip()]


class Relay:
    def __init__(self, namespace: str, path: str, key_name: str, key: str, handle: Handle, log: Callable[[str], None] = print,
                 connect: Callable[..., Awaitable] | None = None, heartbeat: Callable[[], None] | None = None,
                 ttl: int = TOKEN_TTL):
        self.host, self.path = relay_host(namespace), path.strip().strip("/")
        self.key_name, self._key = key_name, key
        self.handle, self.log, self.heartbeat, self.ttl = handle, log, heartbeat, ttl
        self._connect = connect
        self._lock = asyncio.Lock()

    def __repr__(self):  # never the key
        return f"Relay({self.host}/{self.path})"

    @classmethod
    def from_env(cls, handle: Handle, **kw) -> "Relay":
        if missing := missing_settings():
            raise ValueError(f"the relay needs {', '.join(missing)}")
        e = os.environ
        return cls(e["AZURE_RELAY_NAMESPACE"], e["AZURE_RELAY_PATH"], e["AZURE_RELAY_KEY_NAME"].strip(),
                   e["AZURE_RELAY_KEY"].strip(), handle, **kw)

    def token(self) -> str:
        return sas_token(self.host, self.path, self.key_name, self._key, self.ttl)

    @property
    def listen_url(self) -> str:
        """The control-channel URL. Per the Hybrid Connections protocol the listener's token goes in sb-hc-token
        (a header is only defined for senders), so this URL holds the token: never log it."""
        return (f"wss://{self.host}/$hc/{urllib.parse.quote(self.path)}?sb-hc-action=listen&sb-hc-id={uuid.uuid4()}"
                f"&sb-hc-token={urllib.parse.quote(self.token(), safe='')}")

    async def connect(self, url: str, headers: dict | None = None):
        if self._connect:
            return await self._connect(url, headers or {})
        from websockets.asyncio.client import connect

        return await connect(url, additional_headers=headers or {}, max_size=MAX_BODY + 65536, open_timeout=30)

    async def run_forever(self) -> None:
        """Hold the listener open; reconnect with backoff (1 s doubling to 60 s) when it drops."""
        delay = 1
        while True:
            started = time.monotonic()
            try:
                ws = await self.connect(self.listen_url)
                self.log(f"relay: listening on {self.host}/{self.path}")
                await self.session(ws)
                self.log("relay: the connection closed")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # only the type: the exception text could quote the URL, which holds the token
                self.log(f"relay: {type(e).__name__}; reconnecting in {delay} s")
            if time.monotonic() - started > 60:
                delay = 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def session(self, ws) -> None:
        """One control-channel connection: requests in, responses out, the token renewed, a heartbeat kept."""
        tasks = [asyncio.create_task(self._renew(ws)), asyncio.create_task(self._beat())]
        pending: set[asyncio.Task] = set()
        try:
            async for msg in ws:
                if isinstance(msg, (bytes, bytearray)):
                    continue  # a body frame is always read right after its request; a stray one is ignored
                m = json.loads(msg)
                if "request" in m:
                    req = m["request"]
                    # Every request carries an address; one too big for the control channel has the rest "left empty"
                    # (the docs don't say whether an id stays), so no method means: fetch it over the rendezvous.
                    if "method" not in req:
                        t = asyncio.create_task(self._rendezvous(req["address"]))
                    else:
                        body = await ws.recv() if req.get("body") else b""
                        t = asyncio.create_task(self._answer(ws, req, bytes(body) if body else b"", self._lock))
                    pending.add(t)
                    t.add_done_callback(pending.discard)
                # "accept" (a websocket client) isn't something the bot takes: left to time out.
        finally:
            for t in tasks:
                t.cancel()
            if pending:  # answers still being worked out: let them finish (a send on a closed socket just fails)
                await asyncio.gather(*pending, return_exceptions=True)

    async def _answer(self, ws, req: dict, body: bytes, lock: asyncio.Lock) -> None:
        status, out = await self._process(req, body)
        meta = {"response": {"requestId": req.get("id"), "statusCode": status, "statusDescription": REASONS.get(status, ""),
                             "responseHeaders": {"Content-Type": "application/json"} if out else {}, "body": bool(out)}}
        async with lock:  # a response and its body frame must go out together
            await ws.send(json.dumps(meta))
            if out:
                await ws.send(out)

    async def _process(self, req: dict, body: bytes) -> tuple[int, bytes]:
        method, target = req.get("method", ""), req.get("requestTarget", "")
        path = urllib.parse.urlsplit(target).path
        if len(body) > MAX_BODY:
            status, out = 413, b""
        else:
            try:
                status, out = await asyncio.to_thread(self.handle, method, target, req.get("requestHeaders") or {}, body)
            except Exception as e:
                self.log(f"relay: the handler failed ({type(e).__name__})")
                status, out = 500, b""
        self.log(f"relay: {method} {path} -> {status}")
        return status, out

    async def _rendezvous(self, address: str) -> None:
        try:
            ws = await self.connect(address)
            try:
                m = json.loads(await ws.recv())
                req = m.get("request") or {}
                body = await ws.recv() if req.get("body") else b""
                await self._answer(ws, req, bytes(body) if body else b"", asyncio.Lock())
            finally:
                await ws.close()
        except Exception as e:
            self.log(f"relay: a rendezvous failed ({type(e).__name__})")

    async def _renew(self, ws) -> None:
        while True:
            await asyncio.sleep(max(self.ttl - RENEW_BEFORE, 30))
            async with self._lock:
                await ws.send(json.dumps({"renewToken": {"token": self.token()}}))

    async def _beat(self) -> None:
        while self.heartbeat:
            try:
                await asyncio.to_thread(self.heartbeat)
            except Exception as e:
                self.log(f"relay: couldn't record the heartbeat ({type(e).__name__})")
            await asyncio.sleep(60)
