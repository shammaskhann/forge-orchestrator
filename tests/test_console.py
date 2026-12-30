"""The Command Center's demo data and files: they fit the declared shapes and load nothing from outside."""

import re
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from forge import api
from forge.demo import responses

CONSOLE = Path(api.__file__).parent / "console"
SOURCES = [p for p in CONSOLE.rglob("*") if p.suffix in {".js", ".css", ".html", ".svg"}]


@pytest.mark.parametrize("name", sorted(api.RESPONSES))
def test_demo_data_fits_the_declared_shape(name):
    data = responses()[name]
    assert TypeAdapter(api.RESPONSES[name]).validate_python(data) is not None


def test_demo_is_the_same_every_time():
    assert responses() == responses()


def test_demo_covers_the_states_a_screen_has_to_show():
    data = responses()
    states = {i["state"] for i in data["integrations"]}
    assert {"healthy", "degraded", "auth_required"} <= states
    assert any(a["tokens"]["input"] is None for a in data["workflow"]["attempts"])  # not reported, never zero
    assert any(c["decision"] == "denied" for c in data["workflow"]["calls"])
    assert any(a["status"] == "failed" for a in data["workflow"]["attempts"])


def test_the_page_loads_nothing_from_outside():
    allowed = ("http://www.w3.org/", "https://api.github.com")
    for path in SOURCES:
        urls = re.findall(r"https?://[^\s\"'`)<]+", path.read_text(encoding="utf-8"))
        assert [u for u in urls if not u.startswith(allowed)] == [], path.name


def test_the_page_never_turns_text_into_markup():
    risky = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|srcdoc")
    for path in SOURCES:
        if path.suffix == ".js":
            assert not risky.search(path.read_text(encoding="utf-8")), path.name


def test_every_import_exists():
    for path in CONSOLE.rglob("*.js"):
        for target in re.findall(r"^import .*? from \"(\..*?)\"", path.read_text(encoding="utf-8"), re.M):
            assert (path.parent / target).resolve().is_file(), f"{path.name} imports {target}"
