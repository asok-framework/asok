import tracemalloc

import pytest

from asok.admin import Admin
from asok.utils.geo import IPLocation


def _database(tmp_path, *lines):
    path = tmp_path / "geo.csv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return IPLocation(str(path))


@pytest.mark.parametrize(
    "ip, country",
    [
        ("9.255.255.255", "Unknown"),
        ("10.0.0.0", "FR"),
        ("10.0.0.255", "FR"),
        ("10.0.1.0", "Unknown"),
        ("10.0.2.7", "BE"),
        ("not-an-ip", "Unknown"),
        ("2001:db8::1", "Unknown"),
    ],
)
def test_lookup_finds_the_range_even_in_an_unsorted_file(tmp_path, ip, country):
    geo = _database(
        tmp_path,
        "167772672,167772927,Bruxelles,BE,50.8,4.3",
        "broken line",
        "167772160,167772415,,FR,0,0",
    )
    assert geo.lookup(ip)["country"] == country


def test_result_can_be_changed_without_altering_the_database(tmp_path):
    geo = _database(tmp_path, "167772160,167772415,,FR,0,0")
    geo.lookup("10.0.0.1")["country"] = "XX"
    assert geo.lookup("10.0.0.1")["country"] == "FR"


def test_database_stays_small_in_memory(tmp_path):
    lines = [f"{i * 10 + 1},{i * 10 + 10},,C{i % 200},0,0" for i in range(20_000)]
    geo = _database(tmp_path, *lines)
    tracemalloc.start()
    geo.lookup("0.0.0.1")
    used = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    assert used < 2_000_000


def test_active_sessions_show_the_country_name(tmp_path, monkeypatch):
    geo = _database(tmp_path, "1325577216,1325642751,,FR,0,0")
    monkeypatch.setattr(IPLocation, "_instance", geo)
    assert Admin._format_location("79.2.180.74") == "France"
    assert Admin._format_location("8.8.8.8") == "Unknown location"
