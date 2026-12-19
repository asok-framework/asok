import os
import subprocess
import sys

from asok.cli import server

_EXTENSION = "from asok.templates import SafeString\ndef icon(): return SafeString('<svg/>')\n"
_SCRIPT = """
import io
from asok.cli import server
import icon_ext.icons, json
json_module = json
server._purge_cached_modules()
app = server._load_wsgi_and_setup_logging("wsgi.py")
environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "HTTP_HOST": "localhost",
           "wsgi.input": io.BytesIO()}
page = b"".join(app(environ, lambda *a: None)).decode()
import json
assert json is json_module, "unrelated modules must stay loaded"
print("RESULT", "<main><svg/></main>" in page)
"""


def test_extension_html_is_not_escaped_after_the_dev_reload(tmp_path):
    """An extension loaded before the purge kept the old SafeString class."""
    (tmp_path / "icon_ext").mkdir()
    (tmp_path / "icon_ext" / "__init__.py").write_text("")
    (tmp_path / "icon_ext" / "icons.py").write_text(_EXTENSION)
    pages = tmp_path / "src" / "pages"
    pages.mkdir(parents=True)
    (pages / "page.html").write_text("<main>{{ icon }}</main>")
    (tmp_path / "wsgi.py").write_text(
        "from asok import Asok\nfrom icon_ext.icons import icon\n"
        "app = Asok()\napp.share(icon=icon)\n"
    )
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([repo, str(tmp_path)]),
        "SECRET_KEY": "k" * 40,
        "DEBUG": "true",
    }
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "RESULT True" in result.stdout, result.stdout + result.stderr


def test_any_starting_port_is_accepted():
    """The search stopped at 8100, whatever the port asked for."""
    for start in (8100, 20000):
        port = server._find_free_port(start)
        assert port is not None and start <= port < start + 100
