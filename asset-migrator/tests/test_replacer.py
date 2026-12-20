import json

import pytest

from asset_migrator.config import ScanConfig
from asset_migrator.models import Document
from asset_migrator.replacer import ReplaceError, replace_links
from asset_migrator.scanner import scan_document
from conftest import FIXTURES

HOSTS = ["cdn.midjourney.com"]
U = "https://cdn.midjourney.com/"


def run(data, name, mapping):
    doc = Document("d1", name, data)
    occurrences = scan_document(doc, HOSTS, ScanConfig()).occurrences
    return replace_links(doc, occurrences, mapping, HOSTS, ScanConfig())


def test_only_the_link_changes():
    data = f"\ufeff# é\r\n![a]({U}1.png \"t\")  \r\n`{U}1.png`\r\n![b]({U}2.png)".encode()
    out, count = run(data, "a.md", {U + "1.png": "img/x.png"})
    assert count == 1
    assert out == data.replace(f"({U}1.png".encode(), b"(img/x.png")


def test_prefix_urls_are_not_confused():
    out, _ = run(f"![a]({U}1.png) ![b]({U}1.png?w=2)".encode(), "a.md", {U + "1.png": "x.png"})
    assert out == f"![a](x.png) ![b]({U}1.png?w=2)".encode()


def test_json_keeps_formatting_and_escapes():
    text = '{ "z" :1.0,\t"a":"https:\\/\\/cdn.midjourney.com\\/1.png", "b": ["\\u00e9", 1e3] }\n'
    out, _ = run(text.encode(), "a.json", {U + "1.png": "https://x.com/1.png"})
    assert out.decode() == text.replace("cdn.midjourney.com", "x.com")


def test_wrong_scan_is_refused():
    doc = Document("d1", "a.md", f"![a]({U}1.png)".encode())
    occurrences = scan_document(doc, HOSTS, ScanConfig()).occurrences
    with pytest.raises(ReplaceError):
        replace_links(Document("d1", "a.md", b"x" + doc.data), occurrences, {U + "1.png": "y"}, HOSTS, ScanConfig())


@pytest.mark.parametrize("name", ["home.md", "home.json", "home.html"])
def test_sample_files_match_expected_output(name):
    base = U + "a1b2c3d4-1111-4222-8333-44445555666"
    mapping = {f"{base}6/0_1.png": "assets/midjourney/home-001.png",
               f"{base}7/0_0.png": "assets/midjourney/home-002.png"}
    out, count = run((FIXTURES / name).read_bytes(), name, mapping)
    assert out == (FIXTURES / "expected" / name).read_bytes() and count >= 2
    if name.endswith("json"):
        json.loads(out)
