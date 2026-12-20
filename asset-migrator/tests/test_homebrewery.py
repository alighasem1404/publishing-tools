"""Reading Homebrewery files for the page preview."""

import json

import pytest

from asset_migrator.config import Config
from asset_migrator.homebrewery import MARKER, VIEWER, read_book
from asset_migrator.models import Document
from asset_migrator.scanner import scan_document
from conftest import MJ, MJ2

HEADER = "```metadata\ntitle: Test\nrenderer: V3\ntheme: 5eDMG\n```\n\n```css\n.page { color: red }\n```\n\n"
PAGES = f"# One\n![gate]({MJ}) {{width:200px}}\n\\page\n# Two\n<img src='{MJ2}' alt='sea'>\n"


def book(name: str, text: str):
    doc = Document("d", name, text.encode())
    cfg = Config()
    found = scan_document(doc, cfg.sources.allowed_hosts, cfg.scan).occurrences
    return read_book(doc, [(o, n) for n, o in enumerate(found)])


def test_text_file_with_header():
    shown = book("a.md", (HEADER + PAGES).replace("\n", "\r\n"))
    assert (shown.renderer, shown.theme, shown.style) == ("V3", "5eDMG", ".page { color: red }")
    assert shown.text == PAGES.replace(MJ, MARKER.format(0)).replace(MJ2, MARKER.format(1))
    assert shown.shown() == {0, 1}


@pytest.mark.parametrize("wrap", [lambda b: b, lambda b: {"brew": b}, lambda b: [b]])
def test_json_file(wrap):
    brew = {"title": "Test", "text": PAGES, "style": ".x {}", "renderer": "legacy", "theme": "5ePHB"}
    shown = book("a.json", json.dumps(wrap(brew)))
    assert shown.text.startswith("# One") and shown.shown() == {0, 1}
    assert (shown.renderer, shown.style) == ("legacy", ".x {}")


def test_json_whose_text_still_has_the_header():
    shown = book("a.json", json.dumps({"text": HEADER + PAGES}))
    assert shown.text.startswith("# One") and shown.theme == "5eDMG"


def test_json_made_of_parts_shows_every_part():
    parts = [{"title": "A", "text": f"![a]({MJ})\nfirst"}, {"title": "B", "text": f"![b]({MJ2})\nsecond"}]
    shown = book("a.json", json.dumps({"chapters": parts}))
    assert shown.shown() == {0, 1} and shown.text.count("\\page") == 1


def test_json_without_written_text():
    shown = book("a.json", json.dumps({"cover": MJ}))
    assert shown is None or not shown.shown()


def test_own_theme_falls_back_and_says_so():
    shown = book("a.md", HEADER.replace("5eDMG", "'#abc123'") + PAGES)
    assert shown.theme == "5ePHB" and "own Homebrewery theme" in shown.note


@pytest.mark.parametrize("text, renderer", [
    ("{{note\nhi\n}}", "V3"), ("plain", "V3"), ("a\n\\column\nb", "V3"),
    ("<div class='wide'>\nhi\n</div>", "legacy"), ("a\n```\n```\nb", "legacy")])
def test_file_without_header(text, renderer):
    assert book("a.md", text).renderer == renderer


def test_broken_header_is_still_shown():
    assert book("a.md", "```metadata\ntitle: [\n```\n\nhello").text == "hello"
    assert "hello" in book("a.md", "```css\nhello").text


def test_html_has_no_pages():
    assert book("a.html", f"<img src='{MJ}'>") is None


def test_viewer_files_are_complete():
    assert (VIEWER / "index.html").exists() and (VIEWER / "HOMEBREWERY-LICENSE.txt").exists()
    import re
    from urllib.parse import unquote
    for sheet in VIEWER.glob("*.css"):
        for link in re.findall(r'url\("(\./[^"]+)"\)', sheet.read_text(encoding="utf-8")):
            assert (VIEWER / unquote(link)).exists(), f"{sheet.name}: {link}"
