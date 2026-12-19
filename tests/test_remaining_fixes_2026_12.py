"""CLI, ORM shortcuts, profile page and restore to PostgreSQL/MySQL."""

import asyncio
import datetime
import decimal
import hashlib
import importlib
import io
import os
import tarfile
from types import SimpleNamespace

import pytest

from asok import Field, Model, Relation, redirect
from asok.admin import Admin
from asok.backup import _convert_value, _sync_id_sequence, _TableCopy, _upsert_sql
from asok.cli import downloads, generators, runner, server, tools
from asok.core.asok import Asok
from asok.exceptions import RedirectException
from asok.orm.engines import MySQLEngine, PostgresEngine, get_engine
from asok.validation.rules import check_unique

# ── .env: the CLI and the server must read the same values ──────────


@pytest.mark.parametrize("reader", ["server", "main", "shell", "preview"])
def test_env_values_lose_their_quotes_everywhere(tmp_path, monkeypatch, reader):
    (tmp_path / ".env").write_text("RF_KEY=\"a=b c\"\nRF_OTHER='x'\nRF_PLAIN=it's\n")
    monkeypatch.chdir(tmp_path)
    for key in ("RF_KEY", "RF_OTHER", "RF_PLAIN"):
        monkeypatch.setenv(key, "")  # restored on teardown
        os.environ.pop(key)
    if reader == "server":
        for line in (tmp_path / ".env").read_text().splitlines():
            Asok._apply_env_line(line)
    elif reader == "main":
        # `asok.cli.main` is also the name of a function exported by the package.
        importlib.import_module("asok.cli.main")._load_dotenv_file(str(tmp_path))
    elif reader == "shell":
        runner._load_env()
    else:
        server._load_env_file(str(tmp_path / ".env"))
    assert os.environ["RF_KEY"] == "a=b c"
    assert os.environ["RF_OTHER"] == "x"
    assert os.environ["RF_PLAIN"] == "it's"


# ── Generators ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name, filename, class_name",
    [
        ("post", "post.py", "Post"),
        ("blog-post", "blog_post.py", "BlogPost"),
        ("BlogPost", "blogpost.py", "BlogPost"),
    ],
)
def test_generated_model_is_valid_python(
    tmp_path, monkeypatch, name, filename, class_name
):
    monkeypatch.chdir(tmp_path)
    generators.make_model(name)
    source = (tmp_path / "src/models" / filename).read_text()
    compile(source, filename, "exec")
    assert f"class {class_name}(Model):" in source


@pytest.mark.parametrize("make", ["make_model", "make_component"])
def test_generator_refuses_a_name_that_cannot_be_a_class(tmp_path, monkeypatch, make):
    monkeypatch.chdir(tmp_path)
    getattr(generators, make)("2fa")
    assert not list(tmp_path.rglob("2fa.py"))


def test_broken_migration_stops_the_generation(tmp_path, capsys):
    (tmp_path / "0001_a.py").write_text("raise RuntimeError('boom')\n")
    generators._do_make_migration("next", str(tmp_path))
    assert "0001_a.py" in capsys.readouterr().out
    assert [p.name for p in tmp_path.glob("*.py")] == ["0001_a.py"]


# ── ORM shortcuts follow the model's global scopes ──────────────────


class ScopedNote(Model):
    title = Field.String()
    public = Field.Boolean(default=False)
    _search_fields = ["title"]
    _global_scopes = {"public": lambda q: q.where("public", True)}


@pytest.fixture
def notes(tmp_path, monkeypatch):
    engine = get_engine(f"sqlite:///{tmp_path}/rf.sqlite3")
    monkeypatch.setattr(ScopedNote, "get_engine", classmethod(lambda cls, **k: engine))
    ScopedNote.create_table()
    ScopedNote.create(title="open", public=True)
    return ScopedNote.create(title="secret", public=False)


def test_shortcuts_do_not_return_rows_hidden_by_a_scope(notes):
    assert ScopedNote.find(id=notes.id) is None
    assert ScopedNote.find(title="open").title == "open"
    assert [n.title for n in ScopedNote.all(order_by="-id", limit=5)] == ["open"]
    assert ScopedNote.count() == 1
    assert not ScopedNote.exists(title="secret")


def test_framework_still_sees_the_row(notes):
    ScopedNote.query().without_global_scopes().where("id", notes.id).update(title="new")
    assert notes.refresh().title == "new"
    assert not check_unique("new", "ScopedNote", "title")


# ── Profile page ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "typed, error", [("", "required"), ("wrong", "incorrect"), ("right", None)]
)
def test_changing_the_email_needs_the_current_password(typed, error):
    def field(value=""):
        return SimpleNamespace(value=value, _error=None)

    form = SimpleNamespace(
        _fields={
            "current_password": field(typed),
            "new_password": field(),
            "confirm_password": field(),
        }
    )
    me = SimpleNamespace(
        _fields={"email": 1, "password": 1},
        check_password=lambda _field, value: value == "right",
    )
    admin = Admin.__new__(Admin)
    admin._validate_me_password_change(form, me, {"email": ["a", "b"]})
    shown = form._fields["current_password"]._error
    assert (error in shown) if error else shown is None

    form._fields["current_password"] = field()
    admin._validate_me_password_change(form, me, {"name": ["a", "b"]})
    assert form._fields["current_password"]._error is None


# ── Restore to a server database ────────────────────────────────────


class RfTag(Model):
    name = Field.String()
    live = Field.Boolean(default=False)
    posts = Relation.BelongsToMany("RfPost")


def _tag_table():
    table = _TableCopy("rf_tags")
    table.add_model(RfTag)
    return table


def test_restore_uses_each_database_own_upsert():
    table, fields = _tag_table(), ["id", "name"]
    assert _upsert_sql(PostgresEngine("x"), table, fields) == (
        'INSERT INTO "rf_tags" ("id", "name") VALUES (?, ?) '
        'ON CONFLICT ("id") DO UPDATE SET "id" = EXCLUDED."id", "name" = EXCLUDED."name"'
    )
    assert _upsert_sql(MySQLEngine("x"), table, fields).endswith(
        "ON DUPLICATE KEY UPDATE `id` = VALUES(`id`), `name` = VALUES(`name`)"
    )


def test_restore_moves_the_postgres_id_sequence():
    seen = []
    engine = PostgresEngine("x")
    engine.execute = lambda sql, args=None: seen.append((sql, args))
    _sync_id_sequence(engine, _tag_table())
    assert "setval" in seen[0][0] and seen[0][1] == ['"rf_tags"']


def test_values_are_converted_between_databases(tmp_path):
    sqlite = get_engine(f"sqlite:///{tmp_path}/v.sqlite3")
    postgres = PostgresEngine("x")
    live = RfTag._fields["live"]
    assert _convert_value(sqlite, postgres, live, 1) is True
    for value, stored in [
        (decimal.Decimal("1.50"), "1.50"),
        (datetime.datetime(2026, 12, 19, 8, 30), "2026-12-19T08:30:00"),
        ({"a": 1}, '{"a": 1}'),
        (memoryview(b"x"), b"x"),
        (None, None),
    ]:
        assert _convert_value(postgres, sqlite, None, value) == stored


def test_mysql_column_names_do_not_depend_on_the_server_case():
    engine = MySQLEngine("x")
    engine.execute = lambda sql, args=None: (
        [{"name": "title"}] if "AS name" in sql else [{"COLUMN_NAME": "title"}]
    )
    assert engine.get_table_columns("t") == ["title"]


# ── SSG / ISR pages go through the app's middlewares ────────────────


_SSG_PAGES = {
    "private": "SSG = True\ncalls = []\n"
    "def render(request):\n    calls.append(1)\n    return '<p>secret</p>'\n",
    "news": "REVALIDATE = 60\ndef render(request): return '<p>news</p>'\n",
    "broken": "SSG = True\ndef render(request): raise RuntimeError('boom')\n",
}


@pytest.fixture
def ssg_app(tmp_path):
    for name, source in _SSG_PAGES.items():
        page = tmp_path / "src" / "pages" / name / "page.py"
        page.parent.mkdir(parents=True)
        page.write_text(source)
    app = Asok(root_dir=str(tmp_path))
    app.config.update({"DEBUG": False, "SECRET_KEY": "k" * 40, "RATE_LIMIT": False})
    return app


def _use(app, *middlewares):
    app.middleware_handlers = list(middlewares)
    app._middleware_handlers_reversed = list(reversed(middlewares))


def _visit(app, path, **environ):
    seen = []
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "HTTP_HOST": "example.com",
        "SERVER_NAME": "example.com",
        "SERVER_PORT": "80",
        "REMOTE_ADDR": "10.1.1.1",
        "wsgi.input": io.BytesIO(b""),
        **environ,
    }
    body = app(environ, lambda status, headers, exc=None: seen.append((status, headers)))
    return seen[0][0], dict(seen[0][1]), b"".join(body).decode()


def _login_check(request, next_handler):
    if not request.headers.get("X-Member"):
        request.redirect("/login")
    return next_handler(request)


@pytest.mark.parametrize("path, text", [("/private", "secret"), ("/news", "news")])
@pytest.mark.parametrize("prebuilt", [True, False])
def test_middleware_can_refuse_a_static_page(ssg_app, path, text, prebuilt):
    _use(ssg_app, _login_check)
    if prebuilt:
        ssg_app.pre_generate_ssg_site()
    for _ in range(2):
        status, headers, body = _visit(ssg_app, path)
        assert status.startswith("302") and text not in body
        status, headers, body = _visit(ssg_app, path, HTTP_X_MEMBER="1")
        assert status.startswith("200") and text in body
        assert headers["Cache-Control"] == "private, no-cache"
    assert headers["X-Asok-SSG-Cache"] == "HIT"


def test_static_page_is_rendered_once_behind_a_middleware(ssg_app):
    seen = []

    def count(request, next_handler):
        seen.append(request.path)
        return next_handler(request).replace("secret", "hello")

    _use(ssg_app, count)
    bodies = [_visit(ssg_app, "/private")[2] for _ in range(3)]
    assert all("hello" in body for body in bodies)
    assert seen == ["/private"] * 3  # not called for the page generation itself
    page = ssg_app._load_module(
        os.path.join(ssg_app.root_dir, "src", "pages", "private", "page.py")
    )
    assert len(page.calls) == 1


def test_static_pages_stay_public_without_middleware(ssg_app):
    _use(ssg_app)
    _visit(ssg_app, "/private")
    _, headers, body = _visit(ssg_app, "/private")
    assert "secret" in body and headers["X-Asok-SSG-Cache"] == "HIT"


def test_build_never_freezes_an_error_page(ssg_app):
    ssg_app.pre_generate_ssg_site()
    assert not os.path.exists(ssg_app._get_ssg_cache_file("/broken"))


def test_background_refresh_keeps_the_tenant(ssg_app, monkeypatch):
    from asok.core import ssg_isr

    jobs, tenants = [], []
    monkeypatch.setattr(ssg_isr, "background", lambda *job: jobs.append(job))
    monkeypatch.setattr(
        ssg_app,
        "_generate_ssg_page_sync",
        lambda *a, **k: tenants.append(ssg_isr.get_current_tenant()),
    )
    with ssg_isr.tenant_context("acme"):
        ssg_app._trigger_background_revalidation("/news", "unused")
    function, *args = jobs[0]
    function(*args)
    assert tenants == ["acme"]


# ── Downloaded tools are checked before being installed ─────────────


def test_every_downloadable_tool_has_a_pinned_checksum():
    names = {
        f"tailwindcss@{tools.TAILWIND_VERSION}/{p}"
        for p in tools._TAILWIND_PLATFORMS.values()
    }
    names |= {
        f"libwebp@{tools.IMAGE_VERSION}/{p}" for p in tools._IMAGE_PLATFORMS.values()
    }
    names |= {
        f"esbuild@{tools.ASSETS_VERSION}/{p}" for p in tools._ESBUILD_PLATFORMS.values()
    }
    names |= {f"graphiql/{name}" for name in tools._GRAPHIQL_ASSETS}
    assert names == set(downloads.CHECKSUMS)


@pytest.fixture
def fake_mac(monkeypatch):
    """Serve archives holding a fake binary, as on an Apple Silicon machine."""

    def archive(name):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo(f"package/bin/{name}")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"tool"))
        return buffer.getvalue()

    files = {
        "tailwindcss": b"tool",
        "esbuild": archive("esbuild"),
        "libwebp": archive("cwebp"),
    }
    monkeypatch.setattr(tools._p, "system", lambda: "Darwin")
    monkeypatch.setattr(tools._p, "machine", lambda: "arm64")
    monkeypatch.setattr(
        downloads.urllib.request,
        "urlopen",
        lambda url, timeout: io.BytesIO(next(v for k, v in files.items() if k in url)),
    )
    for name in list(downloads.CHECKSUMS):
        tool = name.split("@")[0]
        if tool in files:
            digest = hashlib.sha256(files[tool]).hexdigest()
            monkeypatch.setitem(downloads.CHECKSUMS, name, digest)
    return files


_INSTALLERS = [
    ("tailwind_install", "tailwindcss"),
    ("assets_install", "esbuild"),
    ("image_install", "cwebp"),
]


@pytest.mark.parametrize("install, binary", _INSTALLERS)
def test_verified_tool_is_installed(tmp_path, fake_mac, install, binary):
    getattr(tools, install)(str(tmp_path), verbose=False)
    path = tmp_path / ".asok" / "bin" / binary
    assert path.read_bytes() == b"tool" and os.access(path, os.X_OK)


@pytest.mark.parametrize("install, binary", _INSTALLERS)
def test_altered_tool_is_refused(tmp_path, fake_mac, install, binary):
    for name in fake_mac:
        fake_mac[name] += b"altered"
    with pytest.raises(RuntimeError, match="checksum"):
        getattr(tools, install)(str(tmp_path), verbose=False)
    assert os.listdir(tmp_path / ".asok" / "bin") == []


def test_installing_esbuild_leaves_the_system_one_alone(tmp_path, fake_mac, monkeypatch):
    system = tmp_path / "esbuild"
    system.write_bytes(b"system")
    monkeypatch.setattr(tools.shutil, "which", lambda name: str(system))
    tools.assets_install(str(tmp_path / "app"), verbose=False)
    assert system.read_bytes() == b"system"


async def _async_login_check(request, next_handler):
    if not request.headers.get("X-Member"):
        request.redirect("/login")
    return await next_handler(request)


def _visit_asgi(app, path, *headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": [(b"host", b"example.com"), *headers],
        "client": ("10.1.1.1", 1),
        "server": ("example.com", 80),
        "scheme": "http",
        "http_version": "1.1",
    }
    asyncio.run(app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in sent[1:]).decode()
    return sent[0]["status"], sent[0]["headers"], body


@pytest.mark.parametrize("middleware", [_login_check, _async_login_check])
@pytest.mark.parametrize("server", ["wsgi", "asgi"])
def test_sync_and_async_middlewares_guard_static_pages(ssg_app, middleware, server):
    _use(ssg_app, middleware)
    ssg_app._has_async_middleware = middleware is _async_login_check
    ssg_app.pre_generate_ssg_site()
    if server == "wsgi":
        refused = _visit(ssg_app, "/private")
        allowed = _visit(ssg_app, "/private", HTTP_X_MEMBER="1")
        statuses = [int(r[0].split()[0]) for r in (refused, allowed)]
    else:
        refused = _visit_asgi(ssg_app, "/private")
        allowed = _visit_asgi(ssg_app, "/private", (b"x-member", b"1"))
        statuses = [refused[0], allowed[0]]
        names = [name.lower() for name, _ in allowed[1]]
        assert names.count(b"cache-control") == 1
    assert statuses == [302, 200]
    assert "secret" not in refused[2] and "secret" in allowed[2]


@pytest.mark.parametrize("path", ["/private", "/news"])
def test_page_cached_at_build_is_still_refused(ssg_app, path):
    """A check that lets the build through must also run for each visitor."""

    def ban(request, next_handler):
        if request.headers.get("X-Banned"):
            request.abort(403)
        return next_handler(request)

    _use(ssg_app, ban)
    ssg_app.pre_generate_ssg_site()
    assert _visit(ssg_app, path)[0].startswith("200")
    assert _visit(ssg_app, path, HTTP_X_BANNED="1")[0].startswith("403")
    assert _visit_asgi(ssg_app, path, (b"x-banned", b"1"))[0] == 403


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("raised, expected", [("redirect('/x')", 302), ("abort(403)", 403)])
def test_redirect_and_abort_work_under_asgi(ssg_app, asynchronous, raised, expected):
    page = os.path.join(ssg_app.root_dir, "src", "pages", "out", "page.py")
    os.makedirs(os.path.dirname(page))
    with open(page, "w") as f:
        f.write("async " * asynchronous)
        f.write(f"def render(request): request.{raised}\n")
    _use(ssg_app, lambda request, next_handler: next_handler(request))
    assert _visit_asgi(ssg_app, "/out")[0] == expected


@pytest.mark.parametrize("url", ["//evil.example", "/\\evil.example", "/\t/evil.example"])
def test_redirect_helper_refuses_disguised_external_urls(url):
    with pytest.raises(ValueError, match="unsafe redirect"):
        redirect(url)


@pytest.mark.parametrize("url", ["/home?next=/a", "page", "https://pay.example/x"])
def test_redirect_helper_accepts_ordinary_urls(url):
    with pytest.raises(RedirectException):
        redirect(url)
