"""Regression tests for the second part of the December 2026 audit.

Covers what the first part left out: admin, ORM, uploads, tables, build.
A few tests only guard what must keep working (a delegate managing ordinary
accounts, for example); the others failed on the code as it was before.
"""

import io
import json
import os
import stat
from types import SimpleNamespace

import pytest

from asok import Asok, Field, Model, Relation
from asok.admin import Admin
from asok.admin.privileges import (
    assignable_role_ids,
    is_protected_account,
    role_exceeds_user,
)
from asok.exceptions import RedirectException
from asok.orm import MODELS_REGISTRY
from asok.request import Request
from asok.request.upload import UploadedFile
from asok.table import Table

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


# ── Fixtures ────────────────────────────────────────────────────────


class User(Model):
    _table = "users"
    email = Field.String()
    name = Field.String()
    password = Field.Password()
    role = Field.String()
    is_admin = Field.Boolean(default=False, protected=True)
    api_token = Field.String(hidden=True)


class Role(Model):
    _table = "roles"
    name = Field.String()
    label = Field.String()
    permissions = Field.String(default="", protected=True)
    users = Relation.BelongsToMany("User")


class Note(Model):
    _table = "notes"
    title = Field.String()
    secret = Field.String(hidden=True)
    user_id = Field.ForeignKey("User")
    created_at = Field.CreatedAt()


class Doc(Model):
    _table = "docs"
    title = Field.String()
    status = Field.String()
    deleted_at = Field.SoftDelete()


@pytest.fixture
def site(monkeypatch, tmp_path):
    app = Asok()
    # Own database: these tests drop and create tables.
    monkeypatch.setenv("DATABASE_URL", str(tmp_path / "site.sqlite3"))
    app.config.update({"SECRET_KEY": "test-secret", "AUTH_MODEL": "User"})
    for model in (User, Role, Note, Doc):
        monkeypatch.setitem(MODELS_REGISTRY, model.__name__, model)
    monkeypatch.delitem(MODELS_REGISTRY, "AdminTrash", raising=False)
    engine = User.get_engine()
    engine.execute("PRAGMA foreign_keys = OFF")
    for table in ("role_user", "notes", "docs", "users", "roles"):
        engine.execute(f"DROP TABLE IF EXISTS {table}")
    for model in (User, Role, Note, Doc):
        model.create_table()
    engine.execute(
        "CREATE TABLE IF NOT EXISTS role_user (user_id INTEGER, role_id INTEGER)"
    )
    admin = Admin(app)
    for model in (User, Role, Note, Doc):
        admin.register(model)
    return app, admin


def _entry(admin, model):
    return next(e for e in admin._registered.values() if e["model"] is model)


def _user(admin, email, perms=None, is_admin=False):
    user = User(email=email, name=email, password="old-password")
    user.is_admin = is_admin
    user.save()
    if perms is not None:
        role = Role.create(_trust=True, name=f"r-{email}", permissions=perms)
        User.get_engine().execute(
            "INSERT INTO role_user (user_id, role_id) VALUES (?, ?)", (user.id, role.id)
        )
    return user


def _request(app, actor, path="/admin", body="", method="POST", query=""):
    raw = body.encode()
    request = Request(
        {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": io.BytesIO(raw),
            "asok.app": app,
        }
    )
    request._user_instance = actor
    request._auth_resolved = True
    request.verify_csrf = lambda *_a, **_k: None
    return request


# ── Admin: accounts and roles ───────────────────────────────────────


def test_delegate_cannot_take_over_an_admin_account(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    clerk = _user(admin, "clerk@x.io", "users.*")
    entry = _entry(admin, User)
    old_hash = User.find(id=boss.id).password

    req = _request(app, clerk, body="email=clerk2%40x.io&password=hacked-password")
    admin._dispatch_item_edit_view(req, entry, User.find(id=boss.id), "users", "POST")
    assert User.find(id=boss.id).password == old_hash
    assert User.find(id=boss.id).email == "boss@x.io"

    for sub in ("delete", "force-delete"):
        admin._dispatch_item_post_subaction(
            _request(app, clerk), entry, User.find(id=boss.id), "users", sub, boss.id
        )
        assert User.find(id=boss.id)

    # Bulk edit and bulk delete
    for action in ("delete", "set:email"):
        body = f"action={action}&ids={boss.id}&bulk_value=x%40x.io"
        with pytest.raises(RedirectException):
            admin._bulk_action(_request(app, clerk, body=body), entry)
        assert User.find(id=boss.id).email == "boss@x.io"


def test_delegate_can_still_manage_accounts_with_rights_they_hold(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*,notes.view")
    other = _user(admin, "other@x.io", "notes.view")
    req = _request(app, clerk, body="email=new%40x.io&name=N")
    with pytest.raises(RedirectException):
        admin._dispatch_item_edit_view(req, _entry(admin, User), other, "users", "POST")
    assert User.find(id=other.id).email == "new@x.io"


def test_delegate_cannot_take_over_an_account_with_more_rights(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*")
    editor = _user(admin, "editor@x.io", "notes.edit")
    entry = _entry(admin, User)
    old_hash = User.find(id=editor.id).password
    req = _request(app, clerk, body="email=mine%40x.io&password=hacked-password")
    admin._dispatch_item_edit_view(req, entry, User.find(id=editor.id), "users", "POST")
    body = f"action=set:email&ids={editor.id}&bulk_value=mine%40x.io"
    with pytest.raises(RedirectException):
        admin._bulk_action(_request(app, clerk, body=body), entry)
    stored = User.find(id=editor.id)
    assert (stored.email, stored.password) == ("editor@x.io", old_hash)


@pytest.mark.parametrize(
    "mine, theirs, protected",
    [
        ("users.*", "", False),
        ("users.*,notes.*", "notes.edit", False),
        ("*", "notes.edit", False),
        ("users.*", "notes.view", True),
        ("users.*,notes.view", "notes.edit", True),
        ("users.*,notes.edit,notes.own", "notes.edit", True),
        ("users.*,notes.edit,notes.own", "notes.edit,notes.own", False),
        ("users.*,notes.edit,notes.own", "users.view", False),
    ],
)
def test_protected_accounts_compare_rights(site, mine, theirs, protected):
    _, admin = site
    clerk = _user(admin, "clerk@x.io", mine)
    other = _user(admin, "other@x.io", theirs)
    assert is_protected_account(clerk, other) is protected


def test_accounts_with_a_plain_admin_role_are_protected(site):
    _, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*")
    boss = SimpleNamespace(is_admin=False, role="admin")
    assert is_protected_account(clerk, boss)
    assert not is_protected_account(boss, clerk)


def test_delegate_cannot_set_a_privileged_role_column(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*,notes.view")
    other = _user(admin, "other@x.io", "notes.view")
    req = _request(app, clerk, body="email=other%40x.io&role=admin")
    with pytest.raises(RedirectException):
        admin._dispatch_item_edit_view(req, _entry(admin, User), other, "users", "POST")
    assert not User.find(id=other.id).role


def test_roles_editor_cannot_grant_rights_they_do_not_hold(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*,roles.edit,notes.view")
    other = _user(admin, "other@x.io")
    star = Role.create(_trust=True, name="star", permissions="*")
    reader = Role.create(_trust=True, name="reader", permissions="notes.view")

    assert role_exceeds_user(clerk, star)
    assert not role_exceeds_user(clerk, reader)

    admin._sync_m2m(_request(app, clerk, body=f"m2m_roles={star.id},{reader.id}"), User, other)
    assert [r.id for r in User.find(id=other.id).roles] == [reader.id]

    # ... nor change their own roles.
    before = [r.id for r in clerk.roles]
    admin._sync_m2m(_request(app, clerk, body=f"m2m_roles={reader.id}"), User, clerk)
    assert [r.id for r in User.find(id=clerk.id).roles] == before

    # ... nor go through the other side of the relation.
    admin._sync_m2m(_request(app, clerk, body=f"m2m_users={clerk.id}"), Role, star)
    assert star.id not in [r.id for r in User.find(id=clerk.id).roles]


def test_stronger_roles_are_kept_when_a_delegate_saves(site):
    _, admin = site
    clerk = _user(admin, "clerk@x.io", "users.*,roles.edit")
    star = Role.create(_trust=True, name="star", permissions="*")
    assert assignable_role_ids(clerk, [], [star.id]) == [star.id]
    boss = SimpleNamespace(is_admin=True)
    assert assignable_role_ids(boss, [], [star.id]) == []


def test_star_role_accounts_are_protected_too(site):
    _, admin = site
    star = _user(admin, "star@x.io", "*")
    clerk = _user(admin, "clerk@x.io", "users.*")
    assert is_protected_account(clerk, star)
    assert not is_protected_account(star, clerk)


def test_admin_can_save_protected_role_permissions(site):
    """The default Role model declares `permissions` protected: it was never saved."""
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    role = Role.create(name="writer")
    entry = _entry(admin, Role)
    req = _request(app, boss, body="name=writer&permissions=notes.edit")
    form, _ = admin._build_form(req, entry, role)
    admin._apply_form(req, entry, role, form)
    assert "notes.edit" in role.permissions


def test_locked_password_is_not_written(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "users.edit,users.lock:password")
    other = _user(admin, "other@x.io", "notes.view")
    old = other.password
    req = _request(app, clerk, body="email=other%40x.io&password=hacked-password")
    entry = _entry(admin, User)
    form, _ = admin._build_form(req, entry, other)
    admin._apply_form(req, entry, other, form)
    assert other.password == old


# ── Admin: other views ──────────────────────────────────────────────


def test_jobs_pages_are_admin_only(site, monkeypatch):
    app, admin = site
    purged = []
    monkeypatch.setattr("asok.admin.views.jobs.purge_dlq", lambda: purged.append(1) or 1)
    clerk = _user(admin, "clerk@x.io", "notes.view")
    req = _request(app, clerk, "/admin/jobs/purge")
    admin._handle_jobs_routes(req, "/jobs/purge", "POST")
    assert purged == []
    assert req.status.startswith("403")

    req = _request(app, clerk, "/admin/jobs", method="GET")
    admin._handle_jobs_routes(req, "/jobs", "GET")
    assert req.status.startswith("403")


def test_bulk_force_delete_is_admin_only(site):
    app, admin = site
    clerk = _user(admin, "clerk@x.io", "docs.*")
    doc = Doc.create(title="a")
    body = f"action=force_delete&ids={doc.id}"
    admin._bulk_action(_request(app, clerk, body=body), _entry(admin, Doc))
    assert Doc.with_trashed().where("id", doc.id).first()


def test_clone_needs_post_and_drops_secrets(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    entry = _entry(admin, Note)
    note = Note.create(title="t", secret="s3cr3t", user_id=boss.id)

    get = _request(app, boss, method="GET")
    admin._dispatch_item_subaction(get, entry, note, "notes", "clone", "GET", note.id)
    assert Note.query().count() == 1

    with pytest.raises(RedirectException):
        admin._dispatch_item_subaction(
            _request(app, boss), entry, note, "notes", "clone", "POST", note.id
        )
    copy = Note.query().order_by("-id").first()
    assert copy.id != note.id and copy.title == "t" and not copy.secret


def test_active_sessions_know_their_owner(site):
    """The query was invalid, its error hidden, and the page showed "User #1"."""
    _, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    owner = admin._fetch_cached_users_map([str(boss.id)])[str(boss.id)]
    assert admin._get_session_user_display_name(owner, str(boss.id)) == "boss@x.io"


def test_clone_gives_unique_texts_their_own_value(site, monkeypatch):
    """The copy kept the slug of the original and was always refused."""

    class Page(Model):
        _table = "clone_pages"
        title = Field.String()
        slug = Field.Slug(populate_from="title")
        code = Field.String(unique=True, nullable=True, max_length=8)
        ref = Field.UUID()

    class Topic(Model):
        _table = "clone_topics"
        title = Field.String()
        slug = Field.Slug(populate_from="title", always_update=True)

    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)

    def clone(item):
        entry = _entry(admin, type(item))
        return admin._create_clone(_request(app, boss), entry, item)

    for model in (Page, Topic):
        monkeypatch.setitem(MODELS_REGISTRY, model.__name__, model)
        model.create_table()
        admin.register(model)

    page = Page.create(title="Hello", code="ABCDEFGH")
    first, second = clone(page), clone(page)
    assert (first.title, first.slug, first.code) == ("Hello", "hello-copy", "ABC-copy")
    assert (second.slug, second.code) == ("hello-copy-2", "A-copy-2")
    assert len({page.ref, first.ref, second.ref}) == 3
    assert clone(Page.create(title="No code")).code is None

    topic = clone(Topic.create(title="News"))
    assert (topic.title, topic.slug) == ("News-copy", "news-copy")


def test_csv_import_respects_own_scope_and_protected_accounts(site):
    app, admin = site
    writer = _user(admin, "w@x.io", "notes.*,notes.own,users.*")
    boss = _user(admin, "boss@x.io", is_admin=True)
    theirs = Note.create(title="theirs", user_id=boss.id)
    req = _request(app, writer)
    entry = _entry(admin, Note)

    assert "user_id" not in admin._importable_fields(Note, req, entry)
    with pytest.raises(PermissionError):
        admin._process_csv_row(Note, {"id": theirs.id, "title": "x"}, True, req, entry)

    # Without "update existing", an id in the file must not overwrite that row.
    admin._process_csv_row(Note, {"id": theirs.id, "title": "x"}, False, req, entry)
    assert Note.find(id=theirs.id).title == "theirs"
    assert Note.query().order_by("-id").first().user_id == writer.id

    with pytest.raises(PermissionError):
        admin._process_csv_row(
            User, {"id": boss.id, "email": "x@x.io"}, True, req, _entry(admin, User)
        )


def test_list_filters_and_chart_follow_the_row_scope(site):
    app, admin = site
    writer = _user(admin, "w@x.io", "notes.*,notes.own")
    boss = _user(admin, "boss@x.io", is_admin=True)
    Note.create(title="mine", user_id=writer.id)
    Note.create(title="private", user_id=boss.id)
    entry = _entry(admin, Note)
    req = _request(app, writer, method="GET")
    assert admin._query_distinct_values(req, entry, "title") == ["mine"]
    assert admin._scoped_list_chart(req, entry)["data"][-1] == 1


def test_scope_callback_using_or_keeps_its_group(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    a = Note.create(title="a", user_id=boss.id)
    b = Note.create(title="b", user_id=boss.id)
    entry = dict(_entry(admin, Note))
    entry["scope"] = lambda _r, q: q.where("title", "a").or_where("title", "b")
    assert admin._lookup_admin_item(_request(app, boss), entry, b.id).id == b.id
    assert admin._lookup_admin_item(_request(app, boss), entry, a.id).id == a.id


def test_lookup_search_works_and_is_literal(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    Note.create(title="50% off", user_id=boss.id)
    Note.create(title="500 items", user_id=boss.id)
    entry = dict(_entry(admin, Note), searchable=["title"])
    req = _request(app, boss, method="GET", query="q=50%25")
    assert [d["label"] for d in json.loads(admin._lookup(req, entry))] == ["50% off"]


def test_secret_columns_are_not_sortable_nor_exported(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    entry = _entry(admin, User)
    for col in ("password", "-password", "api_token"):
        req = _request(app, boss, method="GET", query=f"sort={col}")
        assert "password" not in admin._requested_ordering(req, entry)
        assert "api_token" not in admin._requested_ordering(req, entry)
    assert admin._get_csv_cell_value(boss, "password", User) == "********"


def test_audit_log_never_stores_hidden_values(site):
    _, admin = site
    note = Note(title="t", secret="old-secret")
    before = admin._snapshot(note)
    note.secret = "new-secret"
    diff = admin._diff(before, admin._snapshot(note))
    assert diff == {"secret": ["***", "***"]}


def test_item_survives_when_the_trash_copy_fails(site, monkeypatch):
    app, admin = site

    class Broken:
        @staticmethod
        def create(**_):
            raise RuntimeError("disk full")

    monkeypatch.setitem(MODELS_REGISTRY, "AdminTrash", Broken)
    boss = _user(admin, "boss@x.io", is_admin=True)
    note = Note.create(title="t", user_id=boss.id)
    moved = admin._move_to_admin_trash(_request(app, boss), _entry(admin, Note), note, "notes")
    assert moved is False
    assert Note.find(id=note.id)


def test_restore_from_trash_keeps_protected_fields(site):
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    item = SimpleNamespace(
        id=1,
        object_id=9,
        model_name="Role",
        data=json.dumps({"name": "back", "permissions": "notes.view"}),
        delete=lambda: None,
    )
    admin._do_restore_from_trash(_request(app, boss), item)
    assert Role.find(name="back").permissions == "notes.view"


def test_restore_from_trash_keeps_the_id(site):
    """A new id broke every row that pointed to the deleted one."""
    app, admin = site
    boss = _user(admin, "boss@x.io", is_admin=True)
    first = Note.create(title="first", user_id=boss.id)
    last = Note.create(title="last", user_id=boss.id)

    def restore(note_id, title):
        item = SimpleNamespace(
            id=1,
            object_id=note_id,
            model_name="Note",
            data=json.dumps({"id": note_id, "title": title, "user_id": boss.id}),
            delete=lambda: None,
        )
        admin._do_restore_from_trash(_request(app, boss), item)

    first_id = first.id
    first.delete()
    restore(first_id, "first")
    assert Note.find(id=first_id).title == "first"

    # The id is taken: the existing row is kept, the other gets a new id.
    restore(last.id, "copy")
    assert Note.find(id=last.id).title == "last"
    assert Note.find(title="copy").id not in (first_id, last.id)
    again = Note.create(title="next", user_id=boss.id)
    assert again.id > last.id


def test_login_limit_ignores_the_user_agent(site):
    app, admin = site
    a, b = _request(app, None), _request(app, None)
    a.environ["HTTP_USER_AGENT"], b.environ["HTTP_USER_AGENT"] = "one", "two"
    assert admin._login_rate_key(a) == admin._login_rate_key(b)


def test_password_step_does_not_reset_the_2fa_counter(site, monkeypatch):
    app, admin = site
    user = _user(admin, "boss@x.io", is_admin=True)
    admin._login_limit_max = 3
    monkeypatch.setattr(admin, "_get_user_2fa", lambda _uid: ("secret", True))
    req = _request(app, user)
    req.logout = lambda: None
    admin._login_rate_reset(req)
    admin._login_rate_reset(req, key=admin._twofa_rate_key(user))
    for _ in range(3):
        admin._handle_failed_2fa_login(req, user)
        with pytest.raises(RedirectException):
            admin._handle_login_success(req, user)
    assert admin._twofa_rate_check(req, user)[0] is False

    # Another address still hits the per-account limit.
    admin._login_rate_reset(req)
    assert admin._twofa_rate_check(req, user)[0] is False
    admin._login_rate_reset(req, key=admin._twofa_rate_key(user))


def test_widget_error_is_not_shown(site):
    app, admin = site

    def boom(_request):
        raise ValueError("<script>alert(1)</script>")

    out = admin._run_widget(None, {"title": "w", "size": "s", "render": boom})
    assert "script" not in out["html"]


# ── ORM ─────────────────────────────────────────────────────────────


@pytest.fixture
def docs(site):
    for title, status in (("a", "x"), ("b", "x"), ("c", "y"), ("50% off", "z"), ("500", "z")):
        Doc.create(title=title, status=status)
    Doc.find(title="a").delete()
    return Doc


def test_or_where_does_not_escape_soft_delete(docs):
    rows = docs.query().where("title", "a").or_where("title", "b").get()
    assert [d.title for d in rows] == ["b"]
    assert docs.query().where("title", "a").or_where("title", "b").count() == 1
    # A bulk write must not touch the trashed row either.
    docs.query().where("title", "a").or_where("title", "b").update(status="done")
    assert docs.with_trashed().where("title", "a").first().status == "x"


def test_union_members_keep_their_global_scopes(docs):
    q = docs.query().where("title", "c").union(docs.query().where("title", "a"))
    assert [d.title for d in q.get()] == ["c"]
    assert q.count() == 1
    assert "'c'" in q.raw_sql()


def test_escaped_like_matches_literally(docs):
    assert [d.title for d in docs.query().where_contains("title", "50%").get()] == ["50% off"]
    rows = docs.query().like("title", "50% off", escape_wildcards=True).get()
    assert [d.title for d in rows] == ["50% off"]


def test_nearest_keeps_argument_order(site, monkeypatch):
    engine = Doc.get_engine()
    monkeypatch.setattr(type(engine), "vector_distance_sql", lambda *_: "vec_dist(?)")
    monkeypatch.setattr(type(engine), "prepare_value", lambda _s, _f, v: v)
    q = Doc.query().nearest("title", [1.0]).where("status", "x")
    assert q._build().index("status = ?") < q._build().index("vec_dist(?)")
    assert q._collect_all_args() == ["x", [1.0]]
    assert q._args_for_set_ops() == ["x"]


def test_create_ignores_an_untrusted_id(docs):
    row = docs.find(title="b")
    docs.create(id=row.id, title="overwritten")
    assert docs.find(id=row.id).title == "b"


def test_altering_a_column_keeps_unique_and_indexes(site):
    from asok.orm.migrations.schema import SQLiteSchemaEditor

    engine = User.get_engine()
    engine.execute("DROP TABLE IF EXISTS alter_me")
    engine.execute(
        "CREATE TABLE alter_me (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "email TEXT UNIQUE, age INTEGER, city TEXT)"
    )
    engine.execute("CREATE INDEX idx_city ON alter_me (city)")
    engine.execute("INSERT INTO alter_me (email, age, city) VALUES ('a@x', 1, 'P')")
    SQLiteSchemaEditor(engine, engine).alter_column(
        "AlterMe", "age", {}, {"sql_type": "TEXT", "nullable": True}, table="alter_me"
    )
    names = [r["name"] for r in engine.execute("PRAGMA index_list(alter_me)")]
    assert "idx_city" in names
    with pytest.raises(Exception, match="(?i)unique"):
        engine.execute("INSERT INTO alter_me (email) VALUES ('a@x')")
    assert engine.execute("SELECT city FROM alter_me")[0]["city"] == "P"
    engine.execute("DROP TABLE alter_me")


# ── Tables ──────────────────────────────────────────────────────────


class _Args(dict):
    """Just enough of a request for Table."""


def test_table_hides_private_fields(site):
    user = User(email="u@x.io", password="pw", api_token="tok")
    assert not {"password", "api_token"} & {c.name for c in Table([user]).columns}
    row = Table([user])._fields_item_to_dict(user)
    assert "password" not in row and "api_token" not in row


def test_reactive_table_state_is_escaped(site):
    html_out = Table([{"name": "&#39;}, x: alert(1), y: {&#39;"}]).reactive().render()
    assert "&amp;#39;}" in html_out


def test_table_search_cannot_widen_the_query(docs):
    table = Table(docs.query().where("status", "y"), request=_Args(search="x"))
    table.searchable(["title", "status"])
    assert table._get_data()["items"] == []


def test_table_pagination_is_tolerant_and_keeps_state(docs):
    table = Table(docs.query(), request=_Args(page="abc", search="x&y"))
    assert table._current_page() == 1
    assert table._page_url(2) == "?page=2&search=x%26y"


# ── Uploads, tracing, build, forms ──────────────────────────────────


def test_upload_is_revalidated_with_the_stricter_list(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    upload = UploadedFile("a.png", PNG)
    upload.validate_mime_type()
    with pytest.raises(ValueError):
        upload.save("docs/", allowed_types=["application/pdf"])


def test_private_uploads_never_overwrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths = [
        UploadedFile("a.png", PNG).save(
            "docs/", allowed_types=["image/png"], secure_filename=False, private=True
        )
        for _ in range(2)
    ]
    assert paths[0] != paths[1]
    assert all(stat.S_IMODE(os.stat(p).st_mode) == 0o600 for p in paths)


def test_blocked_traversal_creates_no_folder(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    with pytest.raises(ValueError):
        UploadedFile("a.png", PNG).save("../../../../evil/", allowed_types=["image/png"])
    assert not (tmp_path / "evil").exists()

    from asok.core.storage import LocalStorage

    with pytest.raises(ValueError):
        LocalStorage().save("a.png", PNG, "../../../../evil2")
    assert not (tmp_path / "evil2").exists()


def test_tracing_reads_the_request_status():
    from asok.middleware.tracing import TracingMiddleware

    request = SimpleNamespace(status="500 Internal Server Error")
    assert TracingMiddleware._response_status("body", request) == 500


@pytest.mark.parametrize("output", [".", "..", "src", "src/.."])
def test_build_refuses_to_delete_the_project(tmp_path, output):
    from asok.cli.build import run_build

    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "keep.txt").write_text("precious")
    with pytest.raises(SystemExit):
        run_build(str(project), output=output)
    assert (project / "src" / "keep.txt").read_text() == "precious"


def test_build_replaces_its_own_output_and_skips_env_files(tmp_path):
    from asok.cli.build import _check_output_dir, _clone_project_tree

    (tmp_path / ".env.local").write_text("SECRET=1")
    (tmp_path / "wsgi.py").write_text("")
    dist = str(tmp_path / "dist")
    for _ in range(2):
        _check_output_dir(str(tmp_path), dist)
        _clone_project_tree(str(tmp_path), dist, "dist", False)
    assert "wsgi.py" in os.listdir(dist)
    assert ".env.local" not in os.listdir(dist)


def test_production_env_is_private(tmp_path):
    from asok.cli.build import _write_production_env

    _write_production_env(str(tmp_path))
    mode = stat.S_IMODE(os.stat(tmp_path / ".env.production").st_mode)
    assert mode == 0o600


def test_form_renderers_handle_hostile_values():
    from asok.forms.render import render_otp, render_rating

    field = SimpleNamespace(name="f", value='"><b>x', attrs={"length": 6})
    assert '"><b>' not in render_otp(field, "", {}).split('type="hidden"')[1]
    assert "&quot;&gt;&lt;b&gt;" in render_otp(field, "", {})
    field = SimpleNamespace(name="f", value="abc", attrs={})
    assert 'value="0"' in render_rating(field, "", {})


def test_plain_pages_go_through_user_middleware(tmp_path):
    """In production a plain .html page was served before a login middleware ran."""
    page = tmp_path / "src" / "pages" / "private"
    page.mkdir(parents=True)
    (page / "page.html").write_text("<h1>TOP-SECRET</h1>")
    app = Asok(root_dir=str(tmp_path))
    app.config.update({"SECRET_KEY": "k" * 32, "DEBUG": False})

    def fetch():
        seen = {}
        body = app(
            {
                "REQUEST_METHOD": "GET",
                "PATH_INFO": "/private",
                "QUERY_STRING": "",
                "SERVER_NAME": "localhost",
                "SERVER_PORT": "80",
                "HTTP_HOST": "localhost",
                "REMOTE_ADDR": "127.0.0.1",
                "wsgi.input": io.BytesIO(b""),
                "wsgi.url_scheme": "http",
            },
            lambda status, headers, *_: seen.update(status=status),
        )
        return b"".join(body)

    assert b"TOP-SECRET" in fetch()
    app.use(lambda request, next_handler: "login required")
    assert b"TOP-SECRET" not in fetch()


def test_restoring_an_unknown_snapshot_fails(tmp_path):
    from asok.backup import BackupManager

    latest = tmp_path / "backup.sqlite3"
    latest.write_bytes(b"")
    result = BackupManager.perform_restore(
        source_url=f"sqlite:///{latest}", snapshot_id="backup_typo"
    )
    assert result["success"] is False


def test_incomplete_backup_is_not_a_success(site, tmp_path, monkeypatch):
    from asok.backup import BackupManager

    Doc.create(title="a")

    def broken(*_args):
        raise RuntimeError("disk full")

    cleaned = []
    monkeypatch.setattr(BackupManager, "get_models", classmethod(lambda _c: [Doc]))
    monkeypatch.setattr(BackupManager, "_write_rows", broken)
    monkeypatch.setattr(
        BackupManager, "cleanup_old_snapshots", lambda *_a: cleaned.append(1)
    )
    target = f"sqlite:///{tmp_path / 'backup.sqlite3'}"
    result = BackupManager.perform_backup(target_url=target)
    assert result["success"] is False
    assert "docs" in result["error"]
    assert cleaned == []
    assert not list(tmp_path.rglob("backup_*.sqlite3"))  # no partial file left


def test_default_admin_models_can_be_created(tmp_path):
    """`action` (AdminLog) was refused as reserved: its backup was always empty."""
    from asok.admin import models as sources
    from asok.orm.utils import validate_sql_identifier

    assert "action = Field.String" in sources._DEFAULT_LOG_MODEL_SRC
    assert validate_sql_identifier("action") == "action"


def test_backup_keeps_shared_tables_and_role_assignments(site, tmp_path, monkeypatch):
    from asok.backup import BackupManager

    class Car(Model):
        __tablename__ = "vehicles"
        wheels = Field.Integer()

    class Truck(Model):
        __tablename__ = "vehicles"
        load = Field.Integer(nullable=False, default=0)

    models = [User, Role, Car, Truck]
    monkeypatch.setattr(BackupManager, "get_models", classmethod(lambda _c: models))
    Car.create_table()
    Truck.create_table()
    Car.create(wheels=4)
    _user(site[1], "clerk@x.io", "notes.view")
    target = f"sqlite:///{tmp_path / 'b' / 'backup.sqlite3'}"
    result = BackupManager.perform_backup(target_url=target)
    assert result["success"] is True, result

    engine = User.get_engine()
    engine.execute("DELETE FROM role_user")
    engine.execute("UPDATE vehicles SET wheels = NULL")
    result = BackupManager.perform_restore(source_url=target)
    assert result["success"] is True, result
    assert Car.find(id=1).wheels == 4
    assert len(engine.execute("SELECT * FROM role_user")) == 1
    for name in ("Car", "Truck"):
        MODELS_REGISTRY.pop(name, None)


@pytest.mark.parametrize(
    "host, expected",
    [
        ("example.com", ["wss://example.com", "ws://example.com:8001"]),
        ("192.168.1.5:8000", ["ws://192.168.1.5:8001", "ws://192.168.1.5:8000"]),
        ("[::1]:8000", ["ws://[::1]:8001"]),
        ("evil.com,script-src", []),
        ("*", []),
    ],
)
def test_csp_websocket_host_behind_a_proxy(host, expected):
    app = Asok()
    request = Request({"HTTP_HOST": host, "SERVER_NAME": "127.0.0.1", "asok.app": app})
    sources = app._build_csp(request, "n").split("connect-src ")[1].split(";")[0].split()
    assert not [s for s in sources if "127.0.0.1" in s]
    assert set(expected) <= set(sources)
    if not expected:
        assert sources == ["'self'"]


def _csp(app, host="example.com", scheme="https"):
    environ = {"HTTP_HOST": host, "wsgi.url_scheme": scheme, "asok.app": app}
    csp = app._build_csp(Request(environ), "n")
    return {d.split()[0]: d.split()[1:] for d in csp.rstrip(";").split("; ")}


def test_csp_lists_no_clear_websocket_over_https():
    app = Asok()
    assert _csp(app)["connect-src"] == ["'self'", "wss://example.com"]
    # A local HTTPS server: the client still uses the WebSocket port.
    assert "wss://localhost:8001" in _csp(app, "localhost:8443")["connect-src"]


@pytest.mark.parametrize(
    "headers, csp, expected",
    [
        (True, {}, "'none'"),
        ({"X-Frame-Options": "DENY"}, {}, "'none'"),
        ({"X-Frame-Options": None}, {}, "'none'"),
        ({"X-Frame-Options": "sameorigin"}, {}, "'self'"),
        ({"X-Frame-Options": "SAMEORIGIN"}, {"frame-ancestors": "'none'"}, "'none'"),
    ],
)
def test_frame_ancestors_follows_x_frame_options(headers, csp, expected):
    app = Asok()
    app.config.update({"SECURITY_HEADERS": headers, "CSP": csp})
    assert _csp(app)["frame-ancestors"] == [expected]
