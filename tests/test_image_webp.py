"""The optimized copy of ``photo.png`` is ``photo.png.webp``, and nothing else."""

import mimetypes
import os
import stat
from types import SimpleNamespace

import pytest

from asok.admin.views.media import MediaViewsMixin
from asok.cli import build, tools
from asok.core import storage
from asok.core.asok import Asok
from asok.exceptions import RedirectException
from asok.orm.fileref import FileRef
from asok.request import Request
from asok.request.upload import UploadedFile
from asok.utils import image


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    folder = tmp_path / "src" / "partials" / "uploads"
    folder.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_OPTIMIZATION", "true")
    monkeypatch.setattr(storage, "_storage_instance", storage.LocalStorage())
    return folder


def _static(root, path):
    app = Asok(root_dir=str(root))
    app.config["DEBUG"] = False
    request = Request({"PATH_INFO": "/", "asok.root": str(root), "asok.app": app})
    return request.static(path).split("?")[0]


def test_static_serves_the_copy_made_by_the_optimizer(uploads, tmp_path):
    for name in ("photo.png", "photo.png.webp", "photo.webp"):
        (uploads / name).write_bytes(name.encode())
    assert _static(tmp_path, "uploads/photo.png") == "/uploads/photo.png.webp"


def test_static_never_serves_another_picture(uploads, tmp_path):
    for name in ("photo.png", "photo.webp"):
        (uploads / name).write_bytes(name.encode())
    assert _static(tmp_path, "uploads/photo.png") == "/uploads/photo.png"


def test_static_finds_the_copy_once_the_original_is_removed(uploads, tmp_path):
    (uploads / "photo.png.webp").write_bytes(b"x")
    assert _static(tmp_path, "uploads/photo.png") == "/uploads/photo.png.webp"


@pytest.mark.parametrize("folder", ["", "blog"])
def test_file_field_uses_the_copy_only_when_it_exists(uploads, folder):
    (uploads / folder).mkdir(exist_ok=True)
    ref = FileRef("photo.png", folder)
    url = os.path.join("/uploads", folder, "photo.png")
    (uploads / folder / "photo.webp").write_bytes(b"another picture")
    assert str(ref) == f"{ref}" == url
    (uploads / folder / "photo.png.webp").write_bytes(b"x")
    assert str(ref) == f"{ref}" == url + ".webp"


def test_webp_is_served_as_an_image_everywhere(uploads, tmp_path, monkeypatch):
    monkeypatch.setattr(mimetypes, "guess_type", lambda path: (None, None))
    app = Asok(root_dir=str(tmp_path))
    assert app._resolve_mimetype("photo.png.webp") == "image/webp"


def test_missing_optimizer_is_reported(uploads, tmp_path, caplog):
    (uploads / "photo.png").write_bytes(b"x")
    assert image.optimize_image(str(uploads / "photo.png"), str(tmp_path)) is None
    assert "cwebp is missing" in caplog.text


def _get(root, path):
    app = Asok(root_dir=str(root))
    app.config.update({"DEBUG": False, "SECRET_KEY": "k" * 40})
    seen = []
    environ = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "HTTP_HOST": "localhost"}
    body = app(environ, lambda status, headers, exc=None: seen.append((status, headers)))
    return seen[0][0][:3], dict(seen[0][1]).get("Content-Type"), b"".join(body)


def test_address_written_by_hand_survives_the_build(uploads, tmp_path):
    """Only logo.png.webp is left after `asok build`."""
    (uploads / "logo.png.webp").write_bytes(b"copy")
    assert _get(tmp_path, "/uploads/logo.png") == ("200", "image/webp", b"copy")
    (uploads / "logo.png").write_bytes(b"original")
    assert _get(tmp_path, "/uploads/logo.png") == ("200", "image/png", b"original")


def test_missing_image_is_not_replaced_by_another(uploads, tmp_path):
    (uploads / "logo.webp").write_bytes(b"another picture")
    assert _get(tmp_path, "/uploads/logo.png")[0] == "404"


def test_optimized_copy_cannot_point_outside_the_folder(uploads, tmp_path):
    (tmp_path / "secret").write_bytes(b"secret")
    (uploads / "logo.png.webp").symlink_to(tmp_path / "secret")
    assert _get(tmp_path, "/uploads/logo.png")[0] == "403"


def test_private_image_gives_a_private_copy(uploads, tmp_path, monkeypatch):
    def fake_cwebp(binary, source, output):
        with open(output, "wb") as f:
            f.write(b"x")
        os.chmod(output, 0o644)
        return True

    monkeypatch.setattr(image, "_validate_image_binary", lambda *a: True)
    monkeypatch.setattr(image, "_run_cwebp", fake_cwebp)
    (uploads / "id.png").write_bytes(b"x")
    (uploads / "id.png").chmod(0o600)
    copy = image.optimize_image(str(uploads / "id.png"), str(tmp_path))
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600


def test_upload_never_replaces_an_earlier_optimized_image(uploads):
    (uploads / "a.png.webp").write_bytes(b"earlier")
    path = UploadedFile("a.png", b"x")._write_local_file(
        str(uploads / "a.png"), b"x", False
    )
    assert os.path.basename(path) == "a_1.png"


def test_deleting_an_image_removes_its_copy(uploads, tmp_path):
    for name in ("a.png", "a.png.webp", "a.webp"):
        (uploads / name).write_bytes(b"x")
    views = MediaViewsMixin()
    views.app = SimpleNamespace(root_dir=str(tmp_path))
    views.prefix = "/admin"
    views.t = lambda request, text, **kw: text
    views._require_admin = lambda request: None
    with pytest.raises(RedirectException):
        views._delete_media(SimpleNamespace(flash=lambda *a: None), "a.png")
    assert os.listdir(uploads) == ["a.webp"]


def test_build_does_not_count_images_it_could_not_optimize(uploads):
    assert build._optimize_one_image("a.png", lambda *a, **k: None) is False


def test_modified_image_is_optimized_again(uploads, tmp_path, monkeypatch):
    for name in ("a.png", "a.png.webp"):
        (uploads / name).write_bytes(b"x")
    monkeypatch.setattr(image, "optimize_image", lambda path, **kw: path)
    path = str(uploads / "a.png")
    os.utime(path + ".webp", (100, 100))
    assert tools._optimize_single_file(path, str(tmp_path), False) is True
    os.utime(path, (50, 50))
    assert tools._optimize_single_file(path, str(tmp_path), False) is False
