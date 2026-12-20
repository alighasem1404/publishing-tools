import json

import pytest

from asset_migrator.config import ScanConfig
from asset_migrator.models import Document
from asset_migrator.scanner import ScanError, scan_document, source_key

HOSTS = ["cdn.midjourney.com"]
U = "https://cdn.midjourney.com/"


def scan(text, name="a.md", **options):
    data = text if isinstance(text, bytes) else text.encode()
    return scan_document(Document("d1", name, data), HOSTS, ScanConfig(**options))


def urls(text, name="a.md", **options):
    return [o.url for o in scan(text, name, **options).occurrences]


def test_markdown_inline_forms():
    text = (f'![one]({U}1.png) ![two]({U}2.png "A (title)") ![three](<{U}3.png>)\n'
            f"[![four]({U}4.png)](https://example.com) ![size]({U}5.png =100x200) ![]({U}a_(1).png)\n")
    assert urls(text) == [U + n for n in ("1.png", "2.png", "3.png", "4.png", "5.png", "a_(1).png")]


def test_markdown_spans_and_alt():
    result = scan(f"é ![My *alt*]({U}1.png)")
    occ = result.occurrences[0]
    assert (occ.raw, occ.alt) == (U + "1.png", "My *alt*")


def test_markdown_reference_styles():
    text = f"![full][A b] ![short][] ![bare]\n\n[a  B]: {U}1.png 'x'\n[short]: <{U}2.png>\n[bare]: {U}3.png\n[unused]: {U}4.png\n"
    result = scan(text)
    assert [o.url for o in result.occurrences] == [U + "1.png", U + "2.png", U + "3.png"]
    assert [o.alt for o in result.occurrences] == ["full", "short", "bare"]
    assert [s[1] for s in result.skipped] == [U + "4.png"]


@pytest.mark.parametrize("text", [
    "```\n![x]({u})\n```\n", "~~~md\n![x]({u})\n~~~\n", "text\n\n    ![x]({u})\n",
    "`![x]({u})`", "``a ` ![x]({u})``", "<!-- ![x]({u}) -->", "\\![x]({u})", "> ```\n> ![x]({u})\n> ```\n",
    "- a\n\n  ```\n  ![x]({u})\n  ```\n", "[text]({u})", "plain {u}", "---\nimage: {u}\n---\n"])
def test_markdown_left_alone(text):
    assert urls(text.replace("{u}", U + "1.png")) == []


def test_links_in_other_positions_are_opt_in():
    text = f"---\ncover: {U}0.png\n---\n[a]({U}1.png) and ({U}2.png).\n\n`{U}3.png`\n"
    assert len(scan(text).skipped) == 3
    assert urls(text, include_other_positions=True) == [U + "0.png", U + "1.png", U + "2.png"]


def test_images_around_code_and_crlf():
    text = f"`code`\r\n\r\n```\r\n{U}no.png\r\n```\r\n\r\n![x]({U}1.png)\r\n- item\r\n\r\n  ![y]({U}2.png)\r\n"
    assert urls(text) == [U + "1.png", U + "2.png"]


def test_html_inside_markdown():
    assert urls(f'<div>\n<img alt="Z" src="{U}1.png">\n</div>\n') == [U + "1.png"]


def test_html_attributes_and_entities():
    text = (f'<!-- <img src="{U}0.png"> -->\n<IMG\n  alt="Tom &amp; Jo" SRC = \'{U}1.png?a=1&amp;b=2\' '
            f'srcset="{U}2.png 1x, {U}3,x.png 2x">\n<picture><source srcset="{U}4.png, {U}5.png 2x"></picture>'
            f'<img src={U}6.png><a href="{U}7.png">x</a><script>var a="<img src={U}8.png>"</script>')
    result = scan(text, "a.html")
    assert [o.url for o in result.occurrences] == [
        U + "1.png?a=1&b=2", U + "2.png", U + "3,x.png", U + "4.png", U + "5.png", U + "6.png"]
    assert result.occurrences[0].alt == "Tom & Jo"
    assert result.occurrences[0].raw.endswith("a=1&amp;b=2")
    assert [s[1] for s in result.skipped] == [U + "7.png"]


def test_json_nested_escaped_and_embedded():
    data = {"a": [{"url": U + "1.png", "alt": "Cat"}], "body": f"Hi 😀\n![é]({U}2.png)",
            "html": f'<p>\n\n    <img src="{U}3.png"></p>', U + "key.png": 1, "page": U + "x.html"}
    text = json.dumps(data).replace("/", "\\/")
    result = scan(text, "a.json")
    assert [o.url for o in result.occurrences] == [U + "1.png", U + "2.png", U + "3.png"]
    assert [o.alt for o in result.occurrences][:2] == ["Cat", "é"]
    for occ in result.occurrences:
        assert json.loads(f'"{text[occ.start:occ.end]}"') == occ.url
    assert [s[1] for s in result.skipped] == [U + "x.html"]


def test_json_field_filter():
    text = json.dumps({"hero": {"image": U + "1.png", "other": U + "2.png"}})
    assert urls(text, "a.json", json_fields=["hero.image"]) == [U + "1.png"]
    assert urls(text, "a.json", json_fields=["other"]) == [U + "2.png"]


def test_json_errors():
    with pytest.raises(ScanError, match="line 1"):
        scan("{bad", "a.json")
    with pytest.raises(ScanError, match="deeply"):
        scan("[" * 200_000 + "]" * 200_000, "a.json")


@pytest.mark.parametrize("url", [
    "https://evil.com/cdn.midjourney.com/1.png", "https://cdn.midjourney.com.evil.com/1.png",
    "https://xcdn.midjourney.com/1.png", "https://cdn.midjourney.com@evil.com/1.png",
    "https://user@cdn.midjourney.com/1.png", "https://evil.com\\@cdn.midjourney.com/1.png",
    "ftp://cdn.midjourney.com/1.png", "https://[bad/1.png"])
def test_host_must_match_exactly(url):
    assert source_key(url, HOSTS) is None


def test_source_key_keeps_query_and_normalizes_host():
    assert source_key("HTTPS://CDN.Midjourney.com/A.png?w=2#x", HOSTS) == U + "A.png?w=2"
    assert source_key("//cdn.midjourney.com/a.png", HOSTS) == U + "a.png"
    assert source_key("https://a.example.com/x", ["*.example.com"])


def test_encodings():
    text = f"é ![x]({U}1.png)"
    for data in (b"\xef\xbb\xbf" + text.encode(), b"\xff\xfe" + text.encode("utf-16-le")):
        assert scan(data).occurrences[0].raw == U + "1.png"
    with pytest.raises(ScanError, match="UTF-8"):
        scan(b"\xe9 text")
    with pytest.raises(ScanError, match="unsupported"):
        scan("x", "a.txt")
