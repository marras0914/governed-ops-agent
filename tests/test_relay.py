"""The Azure Relay hybrid connection listener (notify/relay.py). No network: the websockets are fakes."""

import asyncio
import base64
import hashlib
import hmac
import json
import urllib.parse

from opsagent.notify.relay import MAX_BODY, Relay, relay_host, sas_token

KEY = "RELAY-KEY-sEcReT=="
AUTH = "Bearer HEADER-TOKEN-abc"


class FakeWS:
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)

    async def recv(self):
        return self.frames.pop(0)

    async def send(self, m):
        self.sent.append(m)

    async def close(self):
        self.closed = True


def request(id="r1", target="/opsbot/api/messages", method="POST", body=True, **over):
    return json.dumps({"request": {"address": "wss://ns.servicebus.windows.net/$hc/opsbot?sb-hc-action=request&id=r1",
                                   "id": id, "requestTarget": target, "method": method,
                                   "requestHeaders": {"Authorization": AUTH, "Content-Type": "application/json"},
                                   "body": body, **over}})


def relay(handle, logs, connect=None):
    return Relay("ns", "opsbot", "listen", KEY, handle, log=logs.append, connect=connect)


def run(r, ws):
    asyncio.run(r.session(ws))


def responses(ws):
    out, i = [], 0
    while i < len(ws.sent):
        m = json.loads(ws.sent[i])
        if "response" in m:
            body = ws.sent[i + 1] if m["response"]["body"] else b""
            out.append((m["response"], body))
            i += 2 if m["response"]["body"] else 1
        else:
            i += 1
    return out


def test_the_namespace_can_be_a_name_or_a_host():
    assert relay_host("MyNs") == "myns.servicebus.windows.net"
    assert relay_host("myns.servicebus.windows.net") == "myns.servicebus.windows.net"


def test_the_sas_token_is_an_hmac_over_the_resource_and_expiry():
    t = sas_token("ns.servicebus.windows.net", "opsbot", "listen", KEY, ttl=3600, now=1000)
    parts = dict(p.split("=", 1) for p in t.removeprefix("SharedAccessSignature ").split("&"))
    assert parts["se"] == "4600" and parts["skn"] == "listen"
    assert urllib.parse.unquote(parts["sr"]) == "http://ns.servicebus.windows.net/opsbot"
    want = base64.b64encode(hmac.new(KEY.encode(), f"{parts['sr']}\n4600".encode(), hashlib.sha256).digest()).decode()
    assert urllib.parse.unquote(parts["sig"]) == want


def test_an_inline_request_is_handed_over_and_answered():
    seen, logs = [], []

    def handle(method, target, headers, body):
        seen.append((method, target, headers, body))
        return 200, b'{"ok": true}'
    ws = FakeWS([request(), b'{"type": "message", "text": "BODY-TEXT"}'])
    run(relay(handle, logs), ws)
    assert seen == [("POST", "/opsbot/api/messages", {"Authorization": AUTH, "Content-Type": "application/json"},
                     b'{"type": "message", "text": "BODY-TEXT"}')]
    (meta, body), = responses(ws)
    assert meta["requestId"] == "r1" and meta["statusCode"] == 200 and body == b'{"ok": true}'


def test_a_request_without_a_body_and_an_empty_answer():
    ws = FakeWS([request(body=False)])
    run(relay(lambda *a: (202, b""), []), ws)
    (meta, body), = responses(ws)
    assert meta["statusCode"] == 202 and meta["body"] is False


def test_an_oversized_body_is_413_and_never_reaches_the_handler():
    seen = []
    ws = FakeWS([request(), b"x" * (MAX_BODY + 1)])
    run(relay(lambda *a: seen.append(a) or (200, b""), []), ws)
    assert responses(ws)[0][0]["statusCode"] == 413 and not seen


def test_other_paths_get_the_handlers_404():
    from opsagent.notify.teamsbot import BotAuth, Handler, MemoryBotState, TeamsBot
    from opsagent.notify.requests import MemoryStore

    h = Handler(TeamsBot(None, MemoryBotState), BotAuth("a", "t", fetch=lambda u: {}), MemoryStore(),
                lambda *a: iter([]), lambda t: None, set(), relay_path="opsbot")
    ws = FakeWS([request(target="/opsbot/admin"), b"{}", request(id="r2", method="GET", body=False)])
    run(relay(h.http, []), ws)
    assert [m["statusCode"] for m, _ in responses(ws)] == [404, 404]


def test_a_failing_handler_is_a_500():
    def handle(*a):
        raise RuntimeError("boom with BODY-TEXT")
    ws = FakeWS([request(), b"{}"])
    logs = []
    run(relay(handle, logs), ws)
    assert responses(ws)[0][0]["statusCode"] == 500 and not any("BODY-TEXT" in line for line in logs)


def test_a_large_request_comes_over_the_rendezvous():
    rv = FakeWS([request(id="big"), b'{"big": true}'])
    addresses = []

    async def connect(url, headers):
        addresses.append(url)
        return rv
    ws = FakeWS([json.dumps({"request": {"address": "wss://ns.servicebus.windows.net/$hc/opsbot?sb-hc-action=request&id=big",
                                         "id": "big"}})])
    seen = []
    run(relay(lambda m, t, h, b: seen.append(b) or (200, b"{}"), [], connect=connect), ws)
    assert addresses == ["wss://ns.servicebus.windows.net/$hc/opsbot?sb-hc-action=request&id=big"]
    assert seen == [b'{"big": true}'] and responses(rv)[0][0]["requestId"] == "big" and rv.closed
    assert not ws.sent  # the answer went back on the rendezvous, not the control channel


def test_the_listener_passes_its_token_as_sb_hc_token_as_the_protocol_defines():
    calls = []

    async def connect(url, headers):
        calls.append((url, headers))
        raise asyncio.CancelledError  # stop after the first attempt

    r = relay(lambda *a: (200, b""), [], connect=connect)
    try:
        asyncio.run(r.run_forever())
    except asyncio.CancelledError:
        pass
    (url, headers), = calls
    assert url.startswith("wss://ns.servicebus.windows.net/$hc/opsbot?sb-hc-action=listen&sb-hc-id=")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["sb-hc-token"][0].startswith("SharedAccessSignature sr=") and not headers


def test_a_failed_connect_never_logs_the_url_that_holds_the_token():
    logs, attempts = [], []

    async def connect(url, headers):
        attempts.append(url)
        if len(attempts) > 1:
            raise asyncio.CancelledError
        raise OSError(f"could not reach {url}")  # an exception whose text quotes the URL

    async def no_sleep(_):
        return None

    r = relay(lambda *a: (200, b""), logs, connect=connect)
    real_sleep = asyncio.sleep
    asyncio.sleep = no_sleep
    try:
        asyncio.run(r.run_forever())
    except asyncio.CancelledError:
        pass
    finally:
        asyncio.sleep = real_sleep
    assert logs and not any("sig=" in line or "sb-hc-token" in line for line in logs)


def test_the_log_never_holds_a_header_a_body_or_the_key():
    logs = []
    ws = FakeWS([request(), b'{"text": "BODY-TEXT"}'])
    r = relay(lambda *a: (200, b'{"reply": "BODY-TEXT"}'), logs)
    run(r, ws)
    text = "\n".join(logs) + repr(r)
    assert "POST /opsbot/api/messages -> 200" in text
    for secret in ("HEADER-TOKEN", "BODY-TEXT", KEY, "sig="):
        assert secret not in text


def test_the_token_is_renewed_on_the_open_connection():
    r = relay(lambda *a: (200, b""), [])
    r.ttl = 600 + 30  # renew after the 30 s minimum... made instant below

    class Clock(FakeWS):
        pass
    ws = Clock([])

    async def go():
        import opsagent.notify.relay as mod
        real = mod.asyncio.sleep

        async def fast(s):
            await real(0)
        mod.asyncio.sleep = fast
        try:
            task = asyncio.create_task(r._renew(ws))
            for _ in range(5):
                await real(0)
            task.cancel()
        finally:
            mod.asyncio.sleep = real
    asyncio.run(go())
    renewals = [json.loads(m) for m in ws.sent]
    assert renewals and renewals[0]["renewToken"]["token"].startswith("SharedAccessSignature ")
