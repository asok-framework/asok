"""Problems found by checking a live Asok site behind nginx."""

import io

import pytest

from asok import Asok
from asok.core.metrics import MetricsRegistry
from asok.middleware import rate_limit_middleware
from asok.ratelimit import RateLimit


@pytest.fixture
def site(tmp_path, monkeypatch):
    for folder in ("", "articles/[id:int]", "reset/[token]", "homepage"):
        page = tmp_path / "src" / "pages" / folder / "page.py"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("def render(request): return 'ok'")
    registry = MetricsRegistry()
    monkeypatch.setattr("asok.core.metrics.default_metrics", registry)
    app = Asok(root_dir=str(tmp_path))
    app.config.update({"DEBUG": False, "SECRET_KEY": "k" * 40})
    return app, registry


def _get(app, path, ip="10.1.1.1", **environ):
    seen = []
    body = app(
        {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "HTTP_HOST": "example.com",
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "80",
            "REMOTE_ADDR": ip,
            "wsgi.input": io.BytesIO(b""),
            **environ,
        },
        lambda status, headers, exc_info=None: seen.append((status, dict(headers))),
    )
    return (*seen[0], b"".join(body).decode())


def test_metrics_record_routes_not_addresses(site):
    app, registry = site
    for path in ("/", "/articles/7", "/reset/SECRET-TOKEN", "/homepage", "/.env"):
        _get(app, path)
    text = registry.export_prometheus()
    assert "SECRET-TOKEN" not in text and ".env" not in text
    for route in ("/", "/articles/[id:int]", "/reset/[token]", "/homepage", "(other)"):
        assert f'path="{route}"' in text


def test_probing_bots_do_not_fill_the_metrics(site):
    app, registry = site
    app.config["RATE_LIMIT"] = False
    for i in range(30):
        _get(app, f"/wp-{i}.php")
    assert len(registry._http_requests) == 1


def test_metrics_are_closed_in_production_by_default(site):
    app, _ = site
    assert _get(app, "/metrics")[0].startswith("404")
    app.config["METRICS_TOKEN"] = "scrape"
    assert _get(app, "/metrics")[0].startswith("401")
    ok = _get(app, "/metrics", HTTP_AUTHORIZATION="Bearer scrape")
    assert ok[0] == "200 OK"
    app.config.update({"METRICS_TOKEN": None, "METRICS_PUBLIC": True})
    assert _get(app, "/metrics")[0] == "200 OK"


def test_global_rate_limit_answer_is_complete(site):
    app, _ = site
    app.config["RATE_LIMIT_PER_MINUTE"] = 0
    assert rate_limit_middleware in app.middleware_handlers
    status, headers, _ = _get(app, "/", ip="10.1.1.2")
    assert status == "429 Too Many Requests"
    assert 1 <= int(headers["Retry-After"]) <= 60
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_custom_rate_limit_answer_is_complete(site):
    app, _ = site
    app._middleware_handlers_reversed = [RateLimit(1, 60, prefix="site-test")]
    _get(app, "/", ip="10.1.1.3")
    status, headers, _ = _get(app, "/", ip="10.1.1.3")
    assert status == "429 Too Many Requests"
    assert "Retry-After" in headers


def test_multilingual_pages_vary_on_the_language(site):
    app, _ = site
    assert "Accept-Language" not in _get(app, "/")[1].get("Vary", "")
    app.locales = {"fr": {}, "en": {}}
    assert "Accept-Language" in _get(app, "/")[1]["Vary"]


# ── Macros must render with the current visitor's context ─────────────


_MACRO_FILE = (
    "{% macro who() %}[{{ user }}|{{ csrf }}|{{ __('hi') }}]{% endmacro %}"
    "{% macro outer(x) %}{{ x }}{{ who() }}{% endmacro %}"
)


@pytest.mark.parametrize(
    "template",
    [
        "{% from 'm.html' import who %}{{ who() }}",
        "{% from 'm.html' import outer %}{{ outer('') }}",
        "{% import 'm.html' as m %}{{ m.who() }}",
        "{% import 'm.html' as m %}{{ m.outer('') }}",
        "{% macro w() %}[{{ user }}|{{ csrf }}|{{ __('hi') }}]{% endmacro %}{{ w() }}",
    ],
)
@pytest.mark.parametrize("mode", ["render", "stream", "block"])
def test_macro_never_reuses_another_visitors_context(tmp_path, template, mode):
    from asok.templates import engine

    (tmp_path / "m.html").write_text(_MACRO_FILE)
    engine.clear_template_preprocessor_cache()

    def show(user, hello):
        ctx = {"user": user, "csrf": f"token-{user}", "__": lambda key: hello}
        if mode == "block":
            source = template.replace("{{", "{% block b %}{{", 1)
            if "macro w()" in template:
                source = template.replace("{{ w() }}", "{% block b %}{{ w() }}")
            return engine.render_block_string(
                source + "{% endblock %}", "b", ctx, root_dir=str(tmp_path)
            )
        if mode == "stream":
            return "".join(
                engine.stream_template_string(template, ctx, root_dir=str(tmp_path))
            )
        return engine.render_template_string(template, ctx, root_dir=str(tmp_path))

    assert show("alice", "bonjour") == "[alice|token-alice|bonjour]"
    assert show("bob", "hello") == "[bob|token-bob|hello]"


def test_preprocessed_templates_keep_no_request_context(tmp_path):
    """The in-memory template cache must not hold on to a visitor's request."""
    import gc
    import weakref

    from asok.templates import engine

    class Visitor:
        environ = {}

    (tmp_path / "m.html").write_text(_MACRO_FILE)
    engine.clear_template_preprocessor_cache()
    visitor = Visitor()
    ref = weakref.ref(visitor)
    engine.render_template_string(
        "{% import 'm.html' as m %}{{ m.outer('') }}",
        {"user": visitor, "csrf": "", "__": str},
        root_dir=str(tmp_path),
    )
    del visitor
    gc.collect()
    assert ref() is None
