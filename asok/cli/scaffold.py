from __future__ import annotations

import os
import shutil
from typing import Optional

from .style import Style


def _ensure_init_py(directory: str) -> None:
    """Create an empty __init__.py if it doesn't exist in the directory (and no .pyc exists)."""
    if not os.path.isdir(directory):
        return
    init_file = os.path.join(directory, "__init__.py")
    init_file_c = os.path.join(directory, "__init__.pyc")
    if not os.path.exists(init_file) and not os.path.exists(init_file_c):
        try:
            with open(init_file, "w"):
                pass
        except Exception:
            pass


def _check_name_chars(app_name: str) -> None:
    if not app_name.replace("_", "").replace("-", "").isalnum():
        Style.error(
            "Project name must contain only letters, numbers, hyphens, and underscores"
        )
        raise ValueError("Invalid chars")


def _check_name_path(app_name: str) -> None:
    for sep in ("..", "/", "\\"):
        if sep in app_name:
            Style.error("Project name cannot contain path separators or '..'")
            raise ValueError("Path separators")


def _validate_app_name(app_name: str) -> None:
    if app_name == ".":
        return
    if not isinstance(app_name, str):
        Style.error("Invalid project name")
        raise ValueError("Invalid name type")
    if not app_name:
        Style.error("Invalid project name")
        raise ValueError("Empty name")
    if len(app_name) > 100:
        Style.error("Project name too long (max 100 characters)")
        raise ValueError("Name too long")
    _check_name_path(app_name)
    _check_name_chars(app_name)


def _create_directories(root: str) -> None:
    for d in [
        "src",
        "src/components",
        "src/locales",
        "src/middlewares",
        "src/models",
        "src/pages",
        "src/partials/css",
        "src/partials/html",
        "src/partials/images",
        "src/partials/js",
        "src/partials/uploads",
        "src/migrations",
    ]:
        dir_path = os.path.join(root, d)
        os.makedirs(dir_path, exist_ok=True)
        if d in (
            "src/middlewares",
            "src/models",
            "src/migrations",
        ):
            _ensure_init_py(dir_path)


def _write_file(root: str, path: str, content: str) -> None:
    with open(os.path.join(root, path), "w", encoding="utf-8") as f:
        f.write(content)


def _write_scaffold_files(
    root: str, app_name: str, tailwind: bool, admin: bool
) -> None:
    if admin:
        _write_file(
            root,
            "wsgi.py",
            "from asok import Asok\nfrom asok.admin import Admin\n\napp = Asok()\nAdmin(app)\n",
        )
    else:
        _write_file(root, "wsgi.py", "from asok import Asok\n\napp = Asok()\n")

    import secrets

    secret_key = secrets.token_hex(32)
    _write_file(root, ".env", f"DEBUG=true\nSECRET_KEY={secret_key}\n")
    os.chmod(os.path.join(root, ".env"), 0o600)
    _write_file(
        root,
        ".gitignore",
        "__pycache__/\n*.py[cod]\nvenv/\n.venv/\ndb.sqlite3\ndb.sqlite3-shm\ndb.sqlite3-wal\n.env\n.env.*\n.DS_Store\n.asok/\nsrc/partials/uploads/\nsrc/partials/css/base.build.css\n",
    )
    _write_file(root, "src/partials/js/base.js", "")
    _write_file(root, "src/partials/uploads/.gitkeep", "")
    _write_file(root, "src/locales/en.json", "{}\n")
    _write_file(root, "src/locales/fr.json", "{}\n")

    assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
    shutil.copy2(
        os.path.join(assets_dir, "logo.svg"),
        os.path.join(root, "src/partials/images/logo.svg"),
    )

    css_link = "css/base.build.css" if tailwind else "css/base.css"
    _write_file(
        root,
        "src/partials/html/base.html",
        f"""<!DOCTYPE html>
<html lang="{{{{ request.lang }}}}">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="icon" href="{{{{ static('images/logo.svg') }}}}" type="image/svg+xml">
    <title>{{% block title %}}{{% endblock %}} &mdash; {app_name}</title>
    <link rel="stylesheet" href="{{{{ static('{css_link}') }}}}">
    <script type="module" src="{{{{ static('js/base.js') }}}}" nonce="{{{{ request.nonce }}}}"></script>
</head>
<body>
    <main>{{% block main %}}{{% endblock %}}</main>
</body>
</html>
""",
    )

    if tailwind:
        _write_file(root, "src/partials/css/base.css", '@import "tailwindcss";\n')
        _write_file(
            root,
            "src/pages/page.html",
            """{% extends "html/base.html" %}
{% block title %}Welcome{% endblock %}

{% block main %}
    <div class="min-h-screen flex items-center justify-center bg-slate-900 text-slate-200 font-sans">
        <div class="max-w-2xl mx-auto px-5 py-10 text-center">
            <img class="w-24 mx-auto mb-6 opacity-90" src="{{ static('images/logo.svg') }}" alt="Logo Asok">
            <h1 class="text-5xl font-bold mb-4 tracking-tight">Welcome to Asok</h1>
            <p class="text-lg text-slate-400 mb-4">No dependencies—just Python’s standard library</p>
            <p class="text-slate-400">
                Edit
                <code class="bg-slate-800 text-sky-400 px-2 py-1 rounded-md text-sm hover:bg-slate-700 transition">
                    src/pages/page.html
                </code>
                to get started.
            </p>
        </div>
    </div>
{% endblock %}
""",
        )
    else:
        _write_file(
            root,
            "src/partials/css/base.css",
            """* {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}

body {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
  background: #0f172a;
  color: #e2e8f0;
  line-height: 1.6;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
}

.container {
  max-width: 800px;
  padding: 40px 20px;
  text-align: center;
}

img {
  width: 6rem;
  height: auto;
  margin-bottom: 1.5rem;
  opacity: 0.9;
}

h1 {
  font-size: 3rem;
  font-weight: 700;
  margin-bottom: 1rem;
  letter-spacing: -0.02em;
}

p {
  font-size: 1.1rem;
  color: #94a3b8;
  margin-bottom: 1rem;
}

code {
  background: #1e293b;
  padding: 4px 8px;
  border-radius: 6px;
  font-size: 0.95rem;
  color: #38bdf8;
  transition: background 0.2s ease;
}

code:hover {
  background: #334155;
}
""",
        )
        _write_file(
            root,
            "src/pages/page.html",
            """{% extends "html/base.html" %}
{% block title %}Welcome{% endblock %}

{% block main %}
    <div class="container">
        <img src="{{ static('images/logo.svg') }}" alt="Logo Asok">
        <h1>Welcome to Asok</h1>
        <p>No dependencies—just Python’s standard library</p>
        <p>Edit <code>src/pages/page.html</code> to get started.</p>
    </div>
{% endblock %}
""",
        )

    _write_file(
        root,
        "src/pages/page.py",
        "from asok import Request\n\ndef render(request: Request):\n    return request.html('page.html')\n",
    )

    if admin:
        _write_file(
            root,
            "src/models/user.py",
            """from asok import Field, Model, ModelAdmin


class User(Model):
    email = Field.String(unique=True, nullable=False)
    password = Field.Password()
    name = Field.String()
    is_admin = Field.Boolean(default=False, protected=True)
    totp_secret = Field.String(nullable=True, hidden=True, protected=True)
    totp_enabled = Field.Boolean(default=False, protected=True)
    backup_codes = Field.String(nullable=True, hidden=True, protected=True)
    created_at = Field.CreatedAt()

    class Admin(ModelAdmin):
        show_in_overview = False
""",
        )
        _write_file(
            root,
            "src/models/role.py",
            """from asok import Field, Model, ModelAdmin


class Role(Model):
    name = Field.String(unique=True, nullable=False)
    label = Field.String()
    permissions = Field.String(default="")
    created_at = Field.CreatedAt()

    class Admin(ModelAdmin):
        show_in_overview = False

    def __str__(self):
        return self.label or self.name
""",
        )
        _write_file(
            root,
            "src/models/admin_log.py",
            """from asok import Field, Model, ModelAdmin


class AdminLog(Model):
    __tablename__ = "admin_logs"
    user_id = Field.Integer(nullable=True)
    action = Field.String(nullable=False)
    entity = Field.String(nullable=False)
    entity_id = Field.Integer(nullable=True)
    changes = Field.String()
    created_at = Field.CreatedAt()

    class Admin(ModelAdmin):
        label = "Logs"
        slug = "logs"
        group = "System & Audit"
        list_display = ["id", "created_at", "user_id", "action", "entity", "entity_id"]
        list_filter = ["action", "entity"]
        search_fields = ["action", "entity", "changes"]
        show_in_overview = False
        per_page = 50
        can_add = False
        can_edit = False
        can_delete = False
""",
        )
        _write_file(
            root,
            "src/models/admin_trash.py",
            """from asok import Field, Model, ModelAdmin


class AdminTrash(Model):
    __tablename__ = "asok_trash"
    model_name = Field.String(nullable=False)
    model_slug = Field.String(nullable=False)
    object_id = Field.Integer(nullable=True)
    object_repr = Field.String()
    data = Field.Text()
    deleted_by_id = Field.Integer(nullable=True)
    deleted_at = Field.CreatedAt()

    class Admin(ModelAdmin):
        hidden = True
        show_in_overview = False
""",
        )
        _write_file(
            root,
            "src/models/admin_session.py",
            """from asok import Field, Model, ModelAdmin


class AdminSession(Model):
    __tablename__ = "asok_sessions"
    sid = Field.String(unique=True, nullable=False)
    user_id = Field.Integer(nullable=True)
    ip = Field.String()
    user_agent = Field.String()
    device_type = Field.String()
    browser = Field.String()
    os_name = Field.String()
    location = Field.String()
    is_active = Field.Boolean(default=True)
    last_seen = Field.Integer()
    created_at = Field.CreatedAt()
    revoked_at = Field.Integer(nullable=True)

    class Admin(ModelAdmin):
        label = "Sessions"
        slug = "sessions"
        group = "System & Audit"
        list_display = ["id", "created_at", "user_id", "ip", "device_type", "browser", "is_active", "last_seen"]
        list_filter = ["is_active", "device_type", "browser"]
        search_fields = ["sid", "ip", "user_agent", "browser", "os_name"]
        show_in_overview = False
        per_page = 50
        can_add = False
        can_edit = False
        can_delete = False
""",
        )


def _run_post_install_setups(root: str, tailwind: bool, image: bool) -> None:
    from .tools import image_install, tailwind_build, tailwind_install

    if tailwind:
        print()
        try:
            tailwind_install(root, verbose=True)
            tailwind_build(root, minify=False)
        except Exception as e:
            Style.error(f"Tailwind setup failed: {e}")
            print(
                f"  {Style.DIM}You can retry later with: asok tailwind --install{Style.RESET}\n"
            )

    if image:
        print()
        try:
            image_install(root, verbose=True)
            with open(os.path.join(root, ".env"), "a") as f:
                f.write("\nIMAGE_OPTIMIZATION=true\n")
        except Exception as e:
            Style.warn(f"Image optimization setup failed: {e}")


def _resolve_options(
    tailwind: Optional[bool],
    admin: Optional[bool],
    image: Optional[bool],
) -> tuple[bool, bool, bool]:
    if tailwind is None:
        tailwind = Style.confirm("Add Tailwind CSS support?")
    if admin is None:
        admin = Style.confirm("Add Admin interface?")
    if image is None:
        image = Style.confirm("Add Image Optimization (WebP)?")
    return bool(tailwind), bool(admin), bool(image)


def scaffold(
    app_name: str,
    tailwind: Optional[bool] = None,
    admin: Optional[bool] = None,
    image: Optional[bool] = None,
) -> None:
    """Create a new Asok project structure with optional features.

    SECURITY: Validates app_name to prevent path traversal attacks.
    """
    _validate_app_name(app_name)
    tailwind_opt, admin_opt, image_opt = _resolve_options(tailwind, admin, image)

    if app_name == ".":
        root = os.getcwd()
        app_name = os.path.basename(root)
    else:
        root = os.path.join(os.getcwd(), app_name)
        os.makedirs(root, exist_ok=True)

    print(
        f"\n{Style.BOLD}{Style.CYAN}🚀 Creating Asok project: {Style.GREEN}{app_name}{Style.RESET}..."
    )

    _create_directories(root)
    _write_scaffold_files(root, app_name, tailwind_opt, admin_opt)
    _run_post_install_setups(root, tailwind_opt, image_opt)

    print(
        f"\n  {Style.GREEN}{Style.BOLD}✅ Project '{app_name}' created!{Style.RESET}\n"
    )
    if root != os.getcwd():
        print(f"  {Style.DIM}$ cd {app_name}{Style.RESET}")
    print(f"  {Style.DIM}$ asok dev{Style.RESET}\n")
