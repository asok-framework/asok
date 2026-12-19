"""Regression tests for the December 2026 audit: client-side assets.

The scripts run in Node with a minimal fake DOM, on the minified files that ship.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ASOK = Path(__file__).resolve().parent.parent / "asok"
ASSETS = ASOK / "core" / "assets"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def run_js(asset: str, setup: str, expression: str):
    script = (
        "const window = globalThis;\n"
        + setup
        + (ASSETS / asset).read_text(encoding="utf-8")
        + f"\nprocess.stdout.write(JSON.stringify({expression}));"
    )
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


SILENT = "console.warn = console.error = () => {};\n"

FAKE_NODE = """
const attrs = new Map(Object.entries(ATTRS));
const node = {
  tagName: 'P',
  get attributes() { return [...attrs].map(([name, value]) => ({ name, value })); },
  removeAttribute: (name) => attrs.delete(name),
};
globalThis.NodeFilter = { SHOW_ELEMENT: 1 };
globalThis.document = {
  createTreeWalker: () => { const queue = [node]; return { nextNode: () => queue.shift() }; },
};
"""


@needs_node
def test_sanitizer_drops_attributes_the_runtime_acts_on():
    attrs = {
        "class": "note",
        "title": "x",
        "asok-trigger": "load",
        "asok-fetch-post": "/admin/delete",
        "data-block": "main",
        "ws-click": "remove",
        "client:load": "1",
        "onclick": "x()",
    }
    kept = run_js(
        "asok_security_utils.min.js",
        SILENT + FAKE_NODE.replace("ATTRS", json.dumps(attrs)),
        "(AsokSecurity._sanitizeNode({}), [...attrs.keys()])",
    )
    assert kept == ["class", "title"]


@needs_node
def test_sensitive_fields_are_matched_on_whole_words():
    names = ["author", "q", "user_password", "newPassword", "api-key", "csrf_token"]
    flagged = run_js(
        "asok_security_utils.min.js",
        SILENT,
        f"{json.dumps(names)}.filter((n) => "
        "AsokSecurity.hasSensitiveData(new Map([[n, 'v']])))",
    )
    assert flagged == ["user_password", "newPassword", "api-key", "csrf_token"]


@needs_node
def test_server_error_messages_pass_websocket_validation():
    accepted = run_js(
        "asok_security_utils.min.js",
        SILENT,
        "['error', 'render', 'eval'].map((op) => "
        "AsokSecurity.validateWsMessage({ op, cid: 'c1', html: '' }))",
    )
    assert accepted == [True, True, False]


def test_flash_message_is_inserted_as_text():
    source = (ASOK / "admin/static/admin.js").read_text(encoding="utf-8")
    assert "<span>${message}</span>" not in source
    assert "label.textContent = message" in source


def test_toolbar_escapes_values_taken_from_the_page():
    source = (ASOK / "toolbar/static/toolbar.js").read_text(encoding="utf-8")
    for value in ("ev.target", "pathDisplay", "hashDisplay", "entry.sql", "pattern"):
        assert "${" + value + "}" not in source
        assert "${esc(" + value + ")}" in source


@pytest.mark.parametrize(
    "stylesheet",
    [
        "core/assets/asok_transitions",
        "core/assets/asok_widgets",
        "admin/static/admin",
        "api/static/docs",
    ],
)
def test_stylesheets_honour_reduced_motion(stylesheet):
    for suffix in (".css", ".min.css"):
        css = (ASOK / (stylesheet + suffix)).read_text(encoding="utf-8")
        assert "prefers-reduced-motion" in css
