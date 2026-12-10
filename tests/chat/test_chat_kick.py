import asyncio
import base64
import json

import httpx
import pytest

from live_clipper.chat.kick import ACT_URL, KickChat
from live_clipper.chat.registry import make_adapter

BODY = json.dumps({"message_id": "M1", "broadcaster": {"user_id": 5, "channel_slug": "Chan"},
                   "sender": {"user_id": 7, "username": "zed"}, "content": "go [emote:1:KEKW]",
                   "created_at": "2025-01-14T16:08:06Z"}).encode()


def hdrs(mid="M1", sig="", typ="chat.message.sent"):
    return {"Kick-Event-Message-Id": mid, "Kick-Event-Message-Timestamp": "2025-01-14T16:08:06Z",
            "Kick-Event-Signature": sig, "Kick-Event-Type": typ, "Kick-Event-Version": "1"}


def mk(opts=None):
    ev = []
    return KickChat("chan", ev.append, {"access_token": "t"}, {"public_url": "https://x", **(opts or {})}), ev


@pytest.fixture
def no_crypto(monkeypatch):
    """Simulate a worker without the cryptography package (the fallback path) instead of skipping."""
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("simulated: cryptography not installed")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)


def test_unverified_rejected_by_default_and_allowed_by_option(no_crypto):
    ad, ev = mk()
    assert asyncio.run(ad.handle_webhook(hdrs(), BODY)) == 401 and not ev
    ad, ev = mk({"allow_unverified": True})
    assert asyncio.run(ad.handle_webhook(hdrs(), BODY)) == 200
    assert asyncio.run(ad.handle_webhook(hdrs(), BODY)) == 200       # duplicate
    assert len(ev) == 1
    e = ev[0]
    assert (e.user_name, e.emotes, e.msg_id, e.sent_at) == ("zed", ("KEKW",), "M1", 1736870886.0) and ad.health.state == "healthy"


def test_signature_verification_and_dedupe():
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def sign(mid, body):
        return base64.b64encode(key.sign(f"{mid}.2025-01-14T16:08:06Z.".encode() + body, padding.PKCS1v15(), hashes.SHA256())).decode()

    ad, ev = mk({"public_key_pem": pem})

    async def go():
        assert await ad.handle_webhook(hdrs(sig="AAAA"), BODY) == 401
        assert await ad.handle_webhook(hdrs(sig=sign("M1", BODY + b" ")), BODY) == 401   # tampered body
        assert await ad.handle_webhook(hdrs(sig=sign("M1", BODY)), BODY) == 200
        assert await ad.handle_webhook(hdrs(sig=sign("M1", BODY)), BODY) == 200          # redelivery
    asyncio.run(go())
    assert len(ev) == 1


def test_other_channel_ignored(no_crypto):
    ad, ev = mk({"allow_unverified": True})
    other = BODY.replace(b'"Chan"', b'"other"').replace(b'"user_id": 5', b'"user_id": 6')
    assert asyncio.run(ad.handle_webhook(hdrs("M9"), other)) == 200 and not ev


def test_no_public_url_unavailable():
    ad = KickChat("chan", lambda e: None, {"access_token": "t"}, {})
    asyncio.run(ad.run())
    assert ad.health.state == "unavailable" and ad.health.action_needed == ACT_URL


def test_subscribe_flow_and_registry():
    calls = []

    def h(req):
        calls.append((req.method, req.url.path, req.url.params.get("slug"), req.content))
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        if req.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": [{"name": "chat.message.sent", "version": 1, "subscription_id": "s"}]})

    async def go():
        ad = make_adapter("kick", "chan", lambda e: None, {"access_token": "t"},
                          {"public_url": "https://x", "transport": httpx.MockTransport(h), "base_url": "http://k"})
        assert isinstance(ad, KickChat)
        ad.options["sleep"] = lambda s: asyncio.sleep(0.5)
        ad._sleep = ad.options["sleep"]
        ad.start()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if any(c[0] == "POST" for c in calls):
                break
        assert ad.health.state == "connecting" and "waiting for first webhook" in ad.health.detail
        await ad.stop()
    asyncio.run(go())
    post = [c for c in calls if c[0] == "POST"][0]
    assert json.loads(post[3]) == {"broadcaster_user_id": 5, "events": [{"name": "chat.message.sent", "version": 1}], "method": "webhook"}


def _run_once(handler, prep=None):
    calls = []

    def h(req):
        calls.append((req.method, req.url.path, req.content))
        return handler(req)

    async def go():
        ad = make_adapter("kick", "chan", lambda e: None, {"access_token": "t"},
                          {"public_url": "https://x", "transport": httpx.MockTransport(h), "base_url": "http://k"})
        ad.options["sleep"] = ad._sleep = lambda s: asyncio.sleep(5)
        if prep:
            prep(ad)
        ad.start()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if "waiting" in ad.health.detail or "no chat" in ad.health.detail or ad.health.action_needed:
                break
        await ad.stop()
        return ad
    return asyncio.run(go()), calls


def test_a_subscription_for_another_broadcaster_does_not_count():
    def h(req):
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        if req.method == "GET":  # the app's subscription for another channel only
            return httpx.Response(200, json={"data": [{"event": "chat.message.sent", "broadcaster_user_id": 6}]})
        return httpx.Response(200, json={"data": [{"name": "chat.message.sent", "subscription_id": "s"}]})

    _ad, calls = _run_once(h)
    assert [c for c in calls if c[0] == "POST"]  # so this channel gets its own subscription


def test_this_broadcasters_subscription_is_not_made_twice():
    def h(req):
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        return httpx.Response(200, json={"data": [{"event": "chat.message.sent", "broadcaster_user_id": 5}]})

    _ad, calls = _run_once(h)
    assert not [c for c in calls if c[0] == "POST"]


def test_long_silence_after_subscribing_names_the_next_step(monkeypatch):
    from live_clipper.chat import kick as K

    def h(req):
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        return httpx.Response(200, json={"data": [{"event": "chat.message.sent", "broadcaster_user_id": 5}]})

    monkeypatch.setattr(K, "QUIET_S", 0.0)  # every wait already counts as a long one
    ad, _calls = _run_once(h)
    assert "no chat has arrived" in ad.health.detail and ad.health.action_needed == K.ACT_QUIET


def test_chat_that_stops_after_working_names_the_next_step_too(monkeypatch):
    import time as T

    from live_clipper.chat import kick as K

    def h(req):
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        return httpx.Response(200, json={"data": [{"event": "chat.message.sent", "broadcaster_user_id": 5}]})

    def worked_an_hour_ago(ad):
        ad._got_webhook = True
        ad.health.last_message_at = T.time() - 3600

    ad, _calls = _run_once(h, worked_an_hour_ago)
    assert "no chat has arrived in the last 60 min" in ad.health.detail and ad.health.action_needed == K.ACT_QUIET
    assert "Method Not Allowed" in K.ACT_QUIET and "quiet" in K.ACT_QUIET  # a normal answer is not a failure


class FakeKick:
    """The app's subscriptions on a fake Kick API: one for another broadcaster (6) is always there; `fail`
    holds HTTP methods whose next call answers 500 (one entry per failing call)."""

    def __init__(self):
        self.subs = [{"id": "other", "event": "chat.message.sent", "broadcaster_user_id": 6}]
        self.fail, self.calls, self.n = [], [], 0

    def __call__(self, req):
        self.calls.append(req.method)
        if req.method in self.fail:
            self.fail.remove(req.method)
            return httpx.Response(500, text="try later")
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json={"data": [{"broadcaster_user_id": 5, "slug": "chan"}]})
        if req.method == "GET":
            bid = req.url.params.get("broadcaster_user_id")
            return httpx.Response(200, json={"data": [s for s in self.subs if str(s["broadcaster_user_id"]) == bid]})
        if req.method == "POST":
            self.n += 1
            self.subs.append({"id": f"s{self.n}", "event": "chat.message.sent", "broadcaster_user_id": 5})
            return httpx.Response(200, json={"data": [{"name": "chat.message.sent", "subscription_id": f"s{self.n}"}]})
        gone = req.url.params.get_list("id")
        self.subs = [s for s in self.subs if s["id"] not in gone]
        return httpx.Response(204)

    def mine(self):
        return [s["id"] for s in self.subs if s["broadcaster_user_id"] == 5]


def _kick(api, opts=None):
    return make_adapter("kick", "chan", lambda e: None, {"access_token": "t"},
                        {"public_url": "https://x", "transport": httpx.MockTransport(api), "base_url": "http://k",
                         "sleep": lambda s: asyncio.sleep(0.01), **(opts or {})})


async def _until(cond):
    for _ in range(300):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_the_chat_subscription_follows_capture_on_off_on_off():
    api = FakeKick()

    async def go():
        for _ in range(2):                          # gate opens, closes, opens, closes
            ad = _kick(api)
            ad.start()
            await _until(lambda ad=ad: "waiting" in ad.health.detail)
            assert len(api.mine()) == 1
            await ad.stop()
            assert api.mine() == []
    asyncio.run(go())
    assert [s["id"] for s in api.subs] == ["other"]  # another broadcaster's subscription is never touched


def test_a_failed_unsubscribe_is_tried_again_at_the_next_stop():
    api = FakeKick()

    async def go():
        ad = _kick(api)
        ad.start()
        await _until(lambda: "waiting" in ad.health.detail)
        api.fail.append("DELETE")
        await ad.stop()                             # returns: a failed delete never holds up the channel
        assert len(api.mine()) == 1
        ad = _kick(api)
        ad.start()
        await _until(lambda: "waiting" in ad.health.detail)
        assert len(api.mine()) == 1 and api.calls.count("POST") == 1  # the leftover is used, not doubled
        await ad.stop()
        assert api.mine() == []
    asyncio.run(go())


def test_a_failed_subscribe_is_retried():
    api = FakeKick()
    api.fail.append("POST")

    async def go():
        ad = _kick(api)
        ad.start()
        await _until(lambda: "waiting" in ad.health.detail)
        assert len(api.mine()) == 1 and ad.health.reconnects == 1
        await ad.stop()
    asyncio.run(go())
    assert api.mine() == []


def test_a_subscription_another_reader_still_uses_is_kept():
    api = FakeKick()

    async def go():
        a, b = _kick(api), _kick(api)               # e.g. two channel rows for the same Kick channel
        a.start()
        b.start()
        await _until(lambda: "waiting" in a.health.detail and "waiting" in b.health.detail)
        await a.stop()
        assert len(api.mine()) == 1
        await b.stop()
        assert api.mine() == []
    asyncio.run(go())


def test_an_adapter_that_never_subscribed_removes_nothing():
    api = FakeKick()
    api.subs.append({"id": "s9", "event": "chat.message.sent", "broadcaster_user_id": 5})

    async def go():
        ad = _kick(api, {"public_url": ""})
        ad.start()
        await _until(lambda: ad.health.state == "unavailable")
        await ad.stop()
    asyncio.run(go())
    assert api.calls == [] and api.mine() == ["s9"]
