import sys

from asok import Asok
from asok.admin import Admin
from asok.cli.deploy import run_deploy
from asok.request import Request

# `asok.background` is the function: take the module itself.
background = sys.modules["asok.background"]


class FakeRedis:
    def ping(self):
        return True

    def llen(self, key):
        return 3 if key == "asok:queue" else 0

    def zcard(self, key):
        return 0

    def lrange(self, *_):
        return []


class DeadRedis:
    calls = 0

    def __getattr__(self, name):
        def fail(*_):
            DeadRedis.calls += 1
            raise ConnectionError("refused")

        return fail


def _page(monkeypatch, backend, client=None):
    monkeypatch.setenv("ASOK_QUEUE_BACKEND", backend)
    monkeypatch.setattr(background, "_get_redis_client", lambda: client)
    monkeypatch.setattr(background, "_LOCAL_DLQ", [])
    app = Asok()
    app.config["SECRET_KEY"] = "k" * 40
    admin = Admin(app)
    seen = {}
    monkeypatch.setattr(
        admin, "_render", lambda req, name, **ctx: seen.update(ctx) or name
    )
    admin._jobs_dashboard(Request({"PATH_INFO": "/admin/jobs", "asok.app": app}))
    return seen


def test_jobs_page_reports_a_redis_failure_after_one_attempt(monkeypatch):
    """It showed zeros, and waited for one timeout per queue."""
    DeadRedis.calls = 0
    page = _page(monkeypatch, "redis", DeadRedis())
    assert page["queue_status"] == "unavailable"
    assert DeadRedis.calls == 1


def test_jobs_page_shows_the_counts_of_a_working_redis(monkeypatch):
    page = _page(monkeypatch, "redis", FakeRedis())
    assert page["queue_status"] == "ok"
    assert page["counts"]["default"] == 3


def test_jobs_page_knows_there_is_no_queue_in_local_mode(monkeypatch):
    assert _page(monkeypatch, "local")["queue_status"] == "local"


def test_generated_worker_waits_for_both_redis_names(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_deploy(str(tmp_path))
    unit = next(tmp_path.glob("deployment/*-worker.service")).read_text()
    after = next(line for line in unit.splitlines() if line.startswith("After="))
    assert {"redis.service", "redis-server.service"} <= set(after.split())
