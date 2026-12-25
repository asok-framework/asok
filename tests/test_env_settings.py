"""Settings written in .env must reach app.config, with the right type."""

import logging

import pytest

from asok import Asok
from asok.core.asok import _ENV_SETTING_TYPES
from asok.request import Request

KEY = "k" * 40


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", KEY)

    def make(debug="false", **env):
        monkeypatch.setenv("DEBUG", debug)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Asok()

    return make


@pytest.mark.parametrize(
    "name,raw,expected",
    [
        ("APP_URL", "https://example.com", "https://example.com"),
        (
            "ALLOWED_HOSTS",
            "example.com, www.example.com",
            ["example.com", "www.example.com"],
        ),
        ("ALLOWED_HOSTS", "*", "*"),
        ("RATE_LIMIT", "false", False),
        ("RATE_LIMIT_PER_MINUTE", "300", 300),
        ("GRAPHQL_ENABLED", "true", True),
        ("GRAPHQL_MAX_DEPTH", "5", 5),
        ("MAGIC_LINK_TTL", "60", 60),
        ("HTML_MINIFY", "false", False),
        ("GRAPHQL_DISABLE_INTROSPECTION", "false", False),
        ("TRUSTED_PROXIES", "127.0.0.1,10.0.0.1", ["127.0.0.1", "10.0.0.1"]),
        ("TRUSTED_PROXIES", "*", "*"),
    ],
)
def test_env_settings_are_read_with_their_type(make_app, name, raw, expected):
    assert make_app(**{name: raw}).config[name] == expected


def test_settings_absent_from_the_environment_stay_absent(make_app, monkeypatch):
    for name in _ENV_SETTING_TYPES:
        monkeypatch.delenv(name, raising=False)
    config = make_app().config
    assert not config.get("ALLOWED_HOSTS")
    assert "RATE_LIMIT" not in config


@pytest.mark.parametrize("raw", ["ture", ""])
def test_a_typing_error_does_not_turn_a_protection_off(make_app, caplog, raw):
    with caplog.at_level(logging.WARNING):
        app = make_app(CSRF=raw, RATE_LIMIT=raw)
    assert app.config["CSRF"] is True
    assert app.config.get("RATE_LIMIT", True) is True
    assert "CSRF" in caplog.text


def _host(app, host):
    return Request({"HTTP_HOST": host, "PATH_INFO": "/", "asok.app": app}).host


def test_allowed_hosts_from_env_are_enforced(make_app):
    app = make_app(ALLOWED_HOSTS="example.com")
    assert _host(app, "example.com") == "example.com"
    assert _host(app, "evil.example") == "example.com"


def test_the_placeholder_of_old_builds_does_not_break_a_live_site(make_app, caplog):
    with caplog.at_level(logging.WARNING):
        app = make_app(ALLOWED_HOSTS="localhost,127.0.0.1")
    assert _host(app, "example.com") == "example.com"
    assert "ALLOWED_HOSTS" in caplog.text


def test_csp_unsafe_eval_is_off_by_default_and_works(make_app):
    assert "unsafe-eval" not in make_app()._build_csp(None, "n")
    assert "'unsafe-eval'" in make_app(CSP_UNSAFE_EVAL="true")._build_csp(None, "n")


def test_build_leaves_the_domain_to_the_user(tmp_path):
    from asok.cli.build import _write_production_env

    _write_production_env(str(tmp_path))
    lines = (tmp_path / ".env.production").read_text().splitlines()
    assert not [line for line in lines if line.startswith("ALLOWED_HOSTS")]
