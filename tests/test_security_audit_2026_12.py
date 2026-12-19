"""Regression tests for the December 2026 security audit (server side)."""

import asyncio
import importlib
import io
import json
import logging
import time

import pytest

from asok.auth import BearerToken
from asok.cache import Cache, cache_page
from asok.component import Component, exposed
from asok.core import Asok
from asok.orm import Field, Model
from asok.orm.tenant import tenant_context
from asok.request import Request
from asok.session import Session, SessionStore
from asok.testing import TestClient
from asok.ws import Connection, WebSocketServer
from asok.ws.live import on_live_message

SECRET = "a" * 32


class AuditAccount(Model):
    email = Field.String()
    password = Field.Password()
    note = Field.String(hidden=True)

    def describe(self):
        return "called"


@pytest.fixture
def account_db(tmp_path, monkeypatch):
    AuditAccount.close_connections()
    monkeypatch.setattr(AuditAccount, "_db_path", str(tmp_path / "audit.db"))
    AuditAccount.create_table()
    return AuditAccount.create(email="a@example.com", password="s3cret!", note="hush")


def make_request(app, **environ):
    base = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/",
        "REMOTE_ADDR": "127.0.0.1",
        "asok.app": app,
        "asok.secret_key": SECRET,
        "wsgi.input": io.BytesIO(b""),
    }
    base.update(environ)
    return Request(base)


def make_app(**config):
    app = Asok()
    app.config["GRAPHQL_ENABLED"] = True
    app.config["SECRET_KEY"] = SECRET
    app.config.update(config)
    return app


# ── GraphQL ─────────────────────────────────────────────


def _gql(client, query, **kwargs):
    return client.post("/graphql", json_body={"query": query}, **kwargs)


@pytest.mark.parametrize("name", ["__dict__", "_data", "_original", "password", "note"])
def test_graphql_never_exposes_internals_or_protected_fields(account_db, name):
    res = _gql(
        TestClient(make_app()),
        "{ AuditAccount(id: %s) { email %s } }" % (account_db.id, name),
    )
    assert res.json["data"]["AuditAccount"] == {"email": "a@example.com", name: None}


def test_graphql_does_not_expose_methods(account_db):
    res = _gql(
        TestClient(make_app()),
        "{ AuditAccount(id: %s) { email describe } }" % account_db.id,
    )
    assert res.json["data"]["AuditAccount"]["describe"] is None


def test_graphql_protected_fields_are_not_filterable(account_db):
    """A filter on a hidden field would be an oracle for its value."""
    client = TestClient(make_app())
    plural = AuditAccount._table
    hit = _gql(client, '{ %s(note: "hush") { email } }' % plural)
    miss = _gql(client, '{ %s(note: "wrong") { email } }' % plural)
    assert hit.json == miss.json


def test_graphql_post_rejects_cross_site_simple_content_types(account_db):
    from asok.api.graphql import handle_graphql_request

    app = make_app()
    body = json.dumps({"query": "{ __typename }"}).encode()
    for ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
        req = make_request(
            app,
            REQUEST_METHOD="POST",
            CONTENT_TYPE=ctype,
            CONTENT_LENGTH=str(len(body)),
            **{"wsgi.input": io.BytesIO(body)},
        )
        handle_graphql_request(app, req)
        assert req.status.startswith("415")


def test_graphql_hides_internal_errors_in_production(account_db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no such table: /srv/secret/path.db")

    monkeypatch.setattr(AuditAccount, "find", boom)
    res = _gql(TestClient(make_app(DEBUG=False)), "{ AuditAccount(id: 1) { email } }")
    assert "secret" not in json.dumps(res.json)
    assert res.json["errors"]


# ── Tenants ─────────────────────────────────────────────


class _FakeUser:
    def __init__(self, uid):
        self.id = uid


def test_session_opened_in_one_tenant_is_refused_in_another():
    app = make_app()
    req = make_request(app)
    with tenant_context("acme"):
        req.login(_FakeUser(1))
        assert req._resolve_user_id() == 1
    with tenant_context("globex"):
        assert req._resolve_user_id() is None
    assert req._resolve_user_id() is None
    with tenant_context("ACME"):
        assert req._resolve_user_id() == 1


def test_cookie_bound_session_is_refused_in_another_tenant():
    app = make_app()
    req = make_request(app)
    with tenant_context("acme"):
        req.login(_FakeUser(1))
        app._session_store.save(req.session.sid, req.session)
        assert req._check_session_user(1, req.session.sid) == 1
    with tenant_context("globex"):
        assert req._check_session_user(1, req.session.sid) is None


def test_bearer_token_is_bound_to_its_tenant():
    req = make_request(make_app())
    plain = BearerToken.create(req, 1, expires_in=60)
    with tenant_context("acme"):
        token = BearerToken.create(req, 1, expires_in=60)
        assert BearerToken.verify(req, token) == "1"
        assert BearerToken.verify(req, plain) is None
    with tenant_context("globex"):
        assert BearerToken.verify(req, token) is None
    assert BearerToken.verify(req, token) is None
    assert BearerToken.verify(req, plain) == "1"


def test_user_is_resolved_again_when_the_tenant_changes(monkeypatch):
    app = make_app(AUTH_MODEL="AuditAccount")
    req = make_request(app)
    with tenant_context("acme"):
        req.login(_FakeUser(1))
    fresh = make_request(app)
    fresh._session = req.session
    monkeypatch.setattr(
        AuditAccount, "find", classmethod(lambda cls, id: _FakeUser(id))
    )
    assert fresh.user is None  # read before the tenant middleware ran
    with tenant_context("acme"):
        assert fresh.user.id == 1
    with tenant_context("globex"):
        assert fresh.user is None


def test_shared_tenant_sessions_can_be_opted_in():
    app = make_app(TENANT_SHARED_SESSIONS=True)
    req = make_request(app)
    with tenant_context("acme"):
        req.login(_FakeUser(1))
    with tenant_context("globex"):
        assert req._resolve_user_id() == 1


def test_cache_page_separates_tenants():
    cache = Cache()

    class Req:
        method, path, raw_query_string = "GET", "/", ""
        content_type, status, response_headers = "text/html", "200 OK", []

    from asok.orm.tenant import get_current_tenant

    view = cache_page(cache_instance=cache)(lambda r: f"data of {get_current_tenant()}")
    with tenant_context("acme"):
        assert view(Req()) == "data of acme"
    with tenant_context("globex"):
        assert view(Req()) == "data of globex"


def test_cache_page_long_urls_do_not_collide():
    cache = Cache()

    class Req:
        method, path = "GET", "/"
        content_type, status, response_headers = "text/html", "200 OK", []

        def __init__(self, qs):
            self.raw_query_string = qs

    view = cache_page(cache_instance=cache)(lambda r: r.raw_query_string[-1])
    pad = "x=" + "a" * 2100
    assert view(Req(pad + "1")) == "1"
    assert view(Req(pad + "2")) == "2"


# ── Client IP ───────────────────────────────────────────


@pytest.mark.parametrize("trusted", [["10.0.0.1", "10.0.0.2"], "10.0.0.1"])
def test_spoofed_forwarded_for_is_ignored(trusted):
    app = make_app(TRUSTED_PROXIES=trusted)
    req = make_request(
        app, REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.9"
    )
    assert req.ip == "203.0.113.9"


def test_trusted_hops_are_skipped():
    app = make_app(TRUSTED_PROXIES=["10.0.0.1", "10.0.0.2"])
    req = make_request(
        app,
        REMOTE_ADDR="10.0.0.1",
        HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.9, 10.0.0.2",
    )
    assert req.ip == "203.0.113.9"


def test_generated_nginx_config_overwrites_forwarded_for(tmp_path, monkeypatch):
    import stat

    from asok.cli import deploy

    (tmp_path / ".env").write_text("SECRET_KEY=topsecret\n")
    fn = next(
        getattr(deploy, n)
        for n in dir(deploy)
        if "deploy" in n and callable(getattr(deploy, n))
    )
    monkeypatch.setattr("builtins.input", lambda *a: "")
    fn(str(tmp_path))
    conf = next(tmp_path.rglob("nginx.conf")).read_text()
    assert "X-Forwarded-For $remote_addr;" in conf
    assert "proxy_add_x_forwarded_for" not in conf
    for service in tmp_path.rglob("*.service"):
        assert "topsecret" in service.read_text()
        assert stat.S_IMODE(service.stat().st_mode) == 0o600


# ── WebSocket sessions ──────────────────────────────────


class AuditCounter(Component):
    def mount(self, count=0):
        self.count = count

    @exposed
    def increment(self):
        self.count += 1

    def render(self):
        return f"<div>{self.count}</div>"


class _Sock:
    def sendall(self, data):
        pass

    def close(self):
        pass


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", SECRET)

    class App:
        config = {"SECRET_KEY": SECRET}
        secret_key = SECRET

        def _precompile_directives(self, html):
            return html, {}

    app = App()
    app._session_store = SessionStore()
    server = WebSocketServer(app)
    server.app = app
    server.secret_key = SECRET
    sid = app._session_store.generate_sid()
    data = {"user_id": 7, "cart": 1}
    app._session_store.save(sid, data)
    session = Session(data)
    session.sid = sid
    conn = Connection(
        _Sock(),
        ("127.0.0.1", 1),
        "/asok/live",
        {},
        user=_FakeUser(7),
        session=session,
        server=server,
    )
    state = AuditCounter(count=0)._sign_state(SECRET)

    def send(op, **extra):
        on_live_message(server, conn, json.dumps({"op": op, "cid": "c1", **extra}))

    send("join", name="AuditCounter", state=state)
    return app._session_store, sid, conn, send


def test_websocket_does_not_revive_deleted_session(live):
    store, sid, conn, send = live
    store.delete(sid)
    send("call", method="increment")
    assert store.load(sid) is None
    assert conn.user is None


def test_websocket_does_not_revive_logged_out_session(live):
    store, sid, conn, send = live
    store.save(sid, {"_user_id": 7, "_logged_out": True})
    send("call", method="increment")
    assert "user_id" not in store.load(sid)
    assert conn.user is None


def test_websocket_keeps_concurrent_http_changes(live):
    store, sid, conn, send = live
    store.save(sid, {"user_id": 7, "cart": 2})
    send("call", method="increment")
    saved = store.load(sid)
    assert saved["cart"] == 2
    assert "_comp_c1" in saved


# ── ASGI body ───────────────────────────────────────────


def _asgi(app, chunks, headers=()):
    consumed, sent = [], []

    async def receive():
        i = len(consumed)
        consumed.append(i)
        return {
            "type": "http.request",
            "body": chunks[i],
            "more_body": i < len(chunks) - 1,
        }

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": list(headers),
        "client": ("127.0.0.1", 1),
    }
    asyncio.run(app._asgi_call(scope, receive, send))
    return consumed, sent


def test_asgi_stops_reading_oversized_body():
    consumed, sent = _asgi(make_app(MAX_CONTENT_LENGTH=100), [b"x" * 60] * 50)
    assert sent[0]["status"] == 413
    assert len(consumed) == 2


def test_asgi_rejects_declared_oversized_body_without_reading():
    consumed, sent = _asgi(
        make_app(MAX_CONTENT_LENGTH=100),
        [b"x" * 60] * 50,
        headers=[(b"content-length", b"3000")],
    )
    assert sent[0]["status"] == 413
    assert consumed == []


# ── Responses ───────────────────────────────────────────


def test_binary_responses_carry_security_headers():
    app = make_app()
    req = make_request(app)
    req.environ["asok.binary_response"] = b"data"
    req.content_type = "text/plain"
    captured = []
    app._finalize_binary(req, req.environ, False, lambda s, h: captured.extend(h))
    assert ("X-Content-Type-Options", "nosniff") in captured


def test_generic_framework_errors_are_masked_in_production():
    from asok.exceptions import MailError

    app = make_app(DEBUG=False)
    from asok.exceptions import (
        AsokException,
        SecurityError,
        TemplateError,
        ValidationError,
    )

    html = app._map_known_exception(
        make_request(app),
        MailError("smtp://user:hunter2@mail.internal refused"),
        SecurityError,
        ValidationError,
        TemplateError,
        AsokException,
    )
    assert "hunter2" not in str(html)


def test_sql_log_header_respects_toolbar_flag():
    app = make_app(DEBUG=False, TOOLBAR="false")
    req = make_request(app)
    req._asok_sql_log = [{"sql": "SELECT 1", "params": ("secret",)}]
    headers = []
    app._maybe_attach_toolbar_headers(req, headers)
    assert headers == []


# ── Denial of service ───────────────────────────────────


@pytest.mark.parametrize(
    "payload",
    ["[" * 200_000, "[a](" * 50_000, "[a" * 100_000, "[a](b " * 40_000],
    ids=["brackets", "open-links", "labels", "urls"],
)
def test_markdown_links_fallback_is_linear(payload):
    from asok.templates.filters import _fallback_markdown_links

    start = time.perf_counter()
    _fallback_markdown_links(payload)
    assert time.perf_counter() - start < 2


def test_markdown_links_fallback_still_renders_links():
    from asok.templates.filters import _fallback_markdown_links

    out = _fallback_markdown_links("a [x y](https://e.com/p?q=1) [bad](javascript:1)")
    assert '<a href="https://e.com/p?q=1"' in out and ">x y</a>" in out
    assert "javascript" not in out


@pytest.mark.parametrize(
    "payload",
    [
        "<script>" * 100_000,
        "<!--" * 200_000,
        "<script" * 100_000,
        "<a" * 300_000,
        "<img " * 150_000,
        " " * 500_000,
        "<" * 500_000,
        "on" * 400_000,
    ],
    ids=["script", "comment", "open", "a", "img", "space", "lt", "on"],
)
def test_html_sanitizer_is_linear(payload):
    from asok.utils.html_sanitizer import sanitize_html

    start = time.perf_counter()
    sanitize_html(payload)
    assert time.perf_counter() - start < 2


def test_html_sanitizer_still_cleans():
    from asok.utils.html_sanitizer import sanitize_html

    dirty = (
        "a<!-- c --><script>alert(1)</script><strong onclick='x()'>b</strong>"
        '<a href="javascript:1">l</a><STYLE>p{}</STYLE>z'
    )
    out = sanitize_html(dirty)
    for bad in ("alert", "onclick", "javascript", "p{}", "<!--"):
        assert bad not in out
    assert "<strong>b</strong>" in out and out.endswith("z")


def test_local_job_history_is_bounded(monkeypatch):
    background = importlib.import_module("asok.background")

    monkeypatch.setattr(background, "_LOCAL_JOBS", [])
    monkeypatch.setattr(background, "_LOCAL_DLQ", [])
    limit = background._LOCAL_HISTORY_MAX
    for i in range(limit + 50):
        background._record_local_job(str(i), "completed", "f")
        background._push_local_dlq({"id": str(i)}, "err")
    assert len(background._LOCAL_JOBS) == limit
    assert background._LOCAL_JOBS[-1]["id"] == str(limit + 49)
    assert len(background._LOCAL_DLQ) == limit
    assert background._LOCAL_DLQ[0]["id"] == str(limit + 49)


def test_rate_limit_storage_counts_every_concurrent_hit():
    """The first hits of a window must not overwrite each other."""
    from asok.ratelimit import RateLimit

    class RacyCache(Cache):
        def get(self, key, default=None):
            value = super().get(key, default)
            if key.endswith(":count"):
                super().incr(key, 1, ttl=60)  # another worker hits in between
            return value

    limiter = RateLimit("5/m", storage=RacyCache())
    limiter._check_storage("k", time.time())
    assert limiter.storage._store["k:count"][0] >= 1
    plain = RateLimit("5/m", storage=Cache())
    counts = [plain._check_storage("k", time.time())["count"] for _ in range(3)]
    assert counts == [1, 2, 3]


# ── Data leaks and integrity ────────────────────────────


def test_slow_query_log_omits_parameters_in_production(caplog):
    from asok.orm.proxy import record_query_telemetry

    class Req:
        environ = {"asok.app": type("A", (), {"config": {"DEBUG": False}})}

    with caplog.at_level(logging.WARNING, logger="asok.orm"):
        record_query_telemetry("sqlite", Req(), "SELECT ?", ("hunter2",), 9999)
    assert "SLOW QUERY" in caplog.text
    assert "hunter2" not in caplog.text


def test_dlq_retry_refuses_unsigned_jobs(monkeypatch):
    background = importlib.import_module("asok.background")

    class Client:
        def __init__(self):
            self.dlq, self.queue = [], []

        def lrange(self, key, a, b):
            return list(self.dlq)

        def lrem(self, key, n, raw):
            self.dlq.remove(raw)

        def lpush(self, key, value):
            (self.dlq if key == "asok:dlq" else self.queue).insert(0, value)

        def setex(self, *a):
            pass

    client = Client()
    monkeypatch.setenv("SECRET_KEY", SECRET)
    monkeypatch.setattr(background, "_get_redis_client", lambda: client)
    job = {"id": "1", "module": "os", "function": "system", "args": ["id"]}
    client.dlq = [json.dumps(job)]
    assert background._retry_dlq_redis("1") is False
    assert client.queue == []

    from asok.cli.worker import _send_to_dlq

    client.dlq = []
    _send_to_dlq(client, dict(job, id="2"), "boom")
    assert background._parse_job_item(client.dlq[0])["error"] == "boom"
    assert background._retry_dlq_redis("2") is True
    assert len(client.queue) == 1


def test_svg_sanitizer_keeps_camel_case_attributes():
    from asok.utils.svg_sanitizer import sanitize_svg

    out = sanitize_svg(
        b'<svg viewBox="0 0 1 1"><linearGradient gradientUnits="userSpaceOnUse"/>'
        b'<animate attributeName="href"/><animate attributeName="x:href"/>'
        b'<animate attributeName="opacity" to="1"/></svg>'
    ).decode()
    assert 'viewBox="0 0 1 1"' in out
    assert 'gradientUnits="userSpaceOnUse"' in out
    assert 'attributeName="opacity"' in out
    assert "href" not in out
