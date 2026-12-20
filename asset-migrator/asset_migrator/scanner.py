"""Find image references in Markdown, HTML and JSON as exact text spans.

Nothing here rewrites text. Each reference is reported as a span of the
original decoded document, so replacement leaves every other character alone.
"""

from __future__ import annotations

import codecs
import fnmatch
import html
import json
import re
from bisect import bisect_right
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

from markdown_it import MarkdownIt

from .config import ScanConfig, host_allowed
from .models import Document, MigratorError, Occurrence, ScanResult

KINDS = {".md": "markdown", ".markdown": "markdown", ".json": "json",
         ".html": "html", ".htm": "html"}


class ScanError(MigratorError):
    pass


@dataclass(frozen=True)
class Found:
    start: int
    end: int
    url: str
    kind: str
    alt: str = ""


@dataclass
class DecodedText:
    text: str
    encoding: str
    bom: bytes

    def encode(self, text: str) -> bytes:
        return self.bom + text.encode(self.encoding)


def document_kind(name: str) -> str:
    dot = name.rfind(".")
    kind = KINDS.get(name[dot:].lower()) if dot >= 0 else None
    if not kind:
        raise ScanError(f"{name}: unsupported file type. Use .md, .json, .html or .htm.")
    return kind


def decode_document(data: bytes) -> DecodedText:
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                          (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(bom):
            break
    else:
        bom, encoding = b"", "utf-8"
    try:
        return DecodedText(data[len(bom):].decode(encoding), encoding, bom)
    except UnicodeDecodeError:
        raise ScanError("The file is not UTF-8 or UTF-16 text. "
                        "Save it as UTF-8 and try again.") from None


def source_key(url: str, allowed_hosts: list[str]) -> str | None:
    """Canonical key for an approved source URL, or None.

    The query string is kept because it can identify a different image.
    """
    if any(ord(c) < 33 for c in url):
        return None
    try:
        parts = urlsplit(("https:" + url) if url.startswith("//") else url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or "@" in parts.netloc:
        return None
    if not host_allowed(host, allowed_hosts):
        return None
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


# --- helpers ---------------------------------------------------------------

ENTITY_RE = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
MD_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")
URL_RE = re.compile(r"(?:https?:)?//[^\s<>\"'`\\]+", re.I)


def _entities(value: str) -> str:
    return ENTITY_RE.sub(lambda m: html.unescape(m.group()), value)


def _md_unescape(value: str) -> str:
    return _entities(MD_ESCAPE_RE.sub(r"\1", value))


def _blank(text: str, spans: list[tuple[int, int]]) -> str:
    """Replace spans with spaces, keeping line breaks and offsets."""
    out, pos = [], 0
    for start, end in sorted(spans):
        start = max(start, pos)
        if end <= start:
            continue
        out.append(text[pos:start])
        out.append(re.sub(r"[^\r\n]", " ", text[start:end]))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _sweep(text: str) -> list[Found]:
    """Every URL-looking run of text, wherever it appears."""
    found = []
    for match in URL_RE.finditer(text):
        raw, depth, cut = match.group(), 0, None
        for i, char in enumerate(raw):
            if char in "([":
                depth += 1
            elif char in ")]":
                depth -= 1
                if depth < 0:
                    cut = i
                    break
        raw = raw[:cut].rstrip(".,;:!?*")
        found.append(Found(match.start(), match.start() + len(raw), _entities(raw), "other"))
    return found


# --- HTML ------------------------------------------------------------------

ATTR_RE = re.compile(
    r"""([^\s"'>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?""")
IMG_URL_ATTRS = {"src", "data-src"}
IMG_SET_ATTRS = {"srcset", "data-srcset"}


def _srcset(value: str) -> list[tuple[int, int]]:
    """Candidate URL spans, following the HTML srcset parsing rules."""
    spans, i, size = [], 0, len(value)
    while i < size:
        while i < size and (value[i].isspace() or value[i] == ","):
            i += 1
        start = i
        while i < size and not value[i].isspace():
            i += 1
        end = i
        if start == end:
            break
        if value[end - 1] == ",":
            while end > start and value[end - 1] == ",":
                end -= 1
        else:
            depth = 0
            while i < size and (value[i] != "," or depth):
                depth += {"(": 1, ")": -1}.get(value[i], 0)
                i += 1
        spans.append((start, end))
    return spans


class _HtmlScanner(HTMLParser):
    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.found: list[Found] = []
        self.literal: list[tuple[int, int]] = []  # comments, code and scripts
        self.open_tags: list[tuple[str, int]] = []
        self.feed(text)
        self.close()
        self.literal += [(start, len(text)) for _, start in self.open_tags]

    def position(self) -> int:
        line, col = self.getpos()
        return self.line_starts[line - 1] + col

    def handle_comment(self, data):
        start = self.position()
        self.literal.append((start, start + len(data) + 7))

    def handle_endtag(self, tag):
        for i in range(len(self.open_tags) - 1, -1, -1):
            if self.open_tags[i][0] == tag:
                self.literal.append((self.open_tags[i][1], self.position()))
                del self.open_tags[i:]
                break

    def handle_starttag(self, tag, attrs):
        self.handle_startendtag(tag, attrs)
        if tag in ("script", "pre", "code", "textarea"):
            self.open_tags.append((tag, self.position()))

    def handle_startendtag(self, tag, attrs):
        if tag not in ("img", "source"):
            return
        raw, base = self.get_starttag_text() or "", self.position()
        alt, hits = "", []
        for match in ATTR_RE.finditer(raw, len(tag) + 1):
            name = match.group(1).lower()
            group = next((g for g in (2, 3, 4) if match.group(g) is not None), None)
            if group is None:
                continue
            value, at = match.group(group), base + match.start(group)
            if name == "alt" and tag == "img":
                alt = alt or _entities(value).strip()
            elif name in IMG_URL_ATTRS and tag == "img":
                lead = len(value) - len(value.lstrip())
                body = value.strip()
                hits.append((at + lead, at + lead + len(body), body, f"html {name}"))
            elif name in IMG_SET_ATTRS:
                hits += [(at + s, at + e, value[s:e], f"html {name}") for s, e in _srcset(value)]
        self.found += [Found(s, e, _entities(u), kind, alt) for s, e, u, kind in hits]


def _scan_html(text: str) -> tuple[list[Found], str]:
    """Image references, and the text with code and comments blanked."""
    scanner = _HtmlScanner(text)
    return scanner.found, _blank(text, scanner.literal)


# --- Markdown --------------------------------------------------------------

FRONT_MATTER_RE = re.compile(
    r"\A(---|\+\+\+)[ \t]*\r?\n.*?\r?\n(?:\1|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
CODE_SPAN_RE = re.compile(
    r"(?<![`\\])(`+)(?!`)((?:(?!\n[ \t]*\r?\n).)+?)(?<!`)\1(?!`)", re.S)
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
REF_DEF_RE = re.compile(
    r"^[ >]*\[((?:[^\[\]\\]|\\.)+)\]:[ \t]*(?:\r?\n)?[ \t]*(?:<([^<>\r\n]*)>|([^\s<]\S*))", re.M)
AFTER_DEST_RE = re.compile(
    r"""(?:\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)|=\d*x\d*))?\s*\)""",
    re.S)
ANGLE_END_RE = re.compile(r"[>\r\n<]")
BLANK_LINE_RE = re.compile(r"\n[ \t]*\r?\n")
_MD = MarkdownIt("commonmark")


def _escaped(text: str, pos: int) -> bool:
    count = 0
    while pos - count - 1 >= 0 and text[pos - count - 1] == "\\":
        count += 1
    return count % 2 == 1


def _closing_bracket(text: str, pos: int) -> int | None:
    """Index of the ']' matching the '[' at pos, within one paragraph."""
    depth, i = 0, pos
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "\n" and BLANK_LINE_RE.match(text, i):
            return None
        depth += {"[": 1, "]": -1}.get(char, 0)
        if depth == 0:
            return i
        i += 1
    return None


def _destination(text: str, pos: int) -> tuple[int, int] | None:
    """Span of the URL in '(url "title")' where pos is the '('."""
    i = pos + 1
    while i < len(text) and text[i].isspace():
        i += 1
    if text[i:i + 1] == "<":
        close = ANGLE_END_RE.search(text, i + 1)
        if not close or close.group() != ">":
            return None
        start, end, rest = i + 1, close.start(), close.end()
    else:
        start, depth = i, 0
        while i < len(text):
            char = text[i]
            if char == "\\" and i + 1 < len(text) and not text[i + 1].isspace():
                i += 2
                continue
            if char.isspace() or ord(char) < 32:
                break
            if char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        end = rest = i
    if end == start or not AFTER_DEST_RE.match(text, rest):
        return None
    return start, end


def _label(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _scan_markdown(text: str) -> tuple[list[Found], str]:
    """Image references, and the text with code and comments blanked."""
    front = FRONT_MATTER_RE.match(text)
    body = _blank(text, [front.span()]) if front else text
    line_starts = [0] + [m.end() for m in re.finditer(r"\r\n?|\n", body)] + [len(body)]
    code = []
    for token in _MD.parse(body):
        if token.type in ("fence", "code_block") and token.map:
            first, last = token.map
            code.append((line_starts[first], line_starts[min(last, len(line_starts) - 1)]))
    body = _blank(body, code)
    body = _blank(body, [m.span() for m in COMMENT_RE.finditer(body)])
    body = _blank(body, [m.span() for m in CODE_SPAN_RE.finditer(body)])

    definitions: dict[str, tuple[int, int]] = {}
    for match in REF_DEF_RE.finditer(body):
        group = 2 if match.group(2) is not None else 3
        definitions.setdefault(_label(match.group(1)), match.span(group))

    found: dict[tuple[int, int], Found] = {}

    def add(span: tuple[int, int], kind: str, alt: str) -> None:
        if span not in found or (alt and not found[span].alt):
            found[span] = Found(*span, _md_unescape(text[slice(*span)]), kind, alt)

    pos = body.find("![")
    while pos >= 0:
        close = None if _escaped(body, pos) else _closing_bracket(body, pos + 1)
        if close is not None:
            alt = re.sub(r"\s+", " ", _md_unescape(text[pos + 2:close])).strip()
            following = body[close + 1:close + 2]
            span = _destination(body, close + 1) if following == "(" else None
            if span:
                add(span, "markdown image", alt)
            else:
                label = body[pos + 2:close]
                if following == "[":
                    end = _closing_bracket(body, close + 1)
                    label = (body[close + 2:end] if end else "").strip() or label
                if _label(label) in definitions:
                    add(definitions[_label(label)], "markdown reference", alt)
        pos = body.find("![", pos + 2)

    for item in _scan_html(body)[0]:
        found.setdefault((item.start, item.end), item)
    # Front matter takes part only in the opt-in sweep of other positions.
    sweep = text[:front.end()] + body[front.end():] if front else body
    return list(found.values()), sweep


# --- JSON ------------------------------------------------------------------

JSON_STRING_RE = re.compile(r'"((?:[^"\\\x00-\x1f]|\\.)*)"', re.S)
JSON_SCALAR_RE = re.compile(r"[^\s,\]}]+")
JSON_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[\[\]{}]', re.S)
JSON_WS_RE = re.compile(r"\s*")
ALT_KEYS = ("alt", "alttext", "alt_text", "caption", "title", "name")
JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r",
                "t": "\t"}
# Addresses that clearly are not images, so a whole-value URL is left alone.
NOT_IMAGE_RE = re.compile(r"\.(html?|php|mp4|webm|mov|mp3|wav|pdf|zip|js|css|json|txt)$", re.I)


def _json_decode_map(raw: str, base: int) -> tuple[str, list[int]]:
    """Decoded string plus the document offset of each decoded character."""
    chars, offsets, i = [], [], 0
    while i < len(raw):
        offsets.append(base + i)
        if raw[i] != "\\":
            chars.append(raw[i])
            i += 1
        elif raw[i + 1] == "u":
            code = int(raw[i + 2:i + 6], 16)
            i += 6
            if 0xD800 <= code < 0xDC00 and re.match(r"\\u[dD][c-fC-F]", raw[i:i + 4]):
                code = 0x10000 + ((code - 0xD800) << 10) + int(raw[i + 2:i + 6], 16) - 0xDC00
                i += 6
            chars.append(chr(code))
        else:
            chars.append(JSON_ESCAPES[raw[i + 1]])
            i += 2
    offsets.append(base + len(raw))
    return "".join(chars), offsets


def _json_skip(text: str, pos: int) -> int:
    """End offset of the JSON value starting at pos."""
    if text[pos] == '"':
        return JSON_STRING_RE.match(text, pos).end()
    if text[pos] not in "{[":
        return JSON_SCALAR_RE.match(text, pos).end()
    depth = 0
    while True:
        match = JSON_TOKEN_RE.search(text, pos)
        depth += {"{": 1, "[": 1, "}": -1, "]": -1}.get(match.group(), 0)
        pos = match.end()
        if depth == 0:
            return pos


class _JsonScanner:
    """Walks JSON that json.loads already accepted, keeping offsets."""

    def __init__(self, text: str, options: ScanConfig):
        self.text, self.options = text, options
        self.found: list[Found] = []
        self.other: list[Found] = []
        self.value(self.space(0), "", "", {})

    def space(self, pos: int) -> int:
        return JSON_WS_RE.match(self.text, pos).end()

    def value(self, pos: int, path: str, key: str, siblings: dict) -> int:
        char = self.text[pos]
        if char == "{":
            return self.object(pos, path)
        if char == "[":
            pos, index = self.space(pos + 1), 0
            while self.text[pos] != "]":
                pos = self.space(self.value(pos, f"{path}[{index}]", key, siblings))
                index += 1
                if self.text[pos] == ",":
                    pos = self.space(pos + 1)
            return pos + 1
        if char == '"':
            match = JSON_STRING_RE.match(self.text, pos)
            self.string(match, path, key, siblings)
            return match.end()
        return JSON_SCALAR_RE.match(self.text, pos).end()

    def object(self, pos: int, path: str) -> int:
        members, siblings = [], {}
        pos = self.space(pos + 1)
        # Collect direct text members first, so alt text may follow the URL.
        while self.text[pos] != "}":
            match = JSON_STRING_RE.match(self.text, pos)
            key = json.loads(match.group())
            start = self.space(self.space(match.end()) + 1)
            members.append((start, key))
            if self.text[start] == '"':
                siblings.setdefault(key.lower(), JSON_STRING_RE.match(self.text, start).group())
            pos = self.space(_json_skip(self.text, start))
            if self.text[pos] == ",":
                pos = self.space(pos + 1)
        for start, key in members:
            self.value(start, f"{path}.{key}" if path else key, key, siblings)
        return pos + 1

    def string(self, match: re.Match, path: str, key: str, siblings: dict) -> None:
        text, offsets = _json_decode_map(match.group(1), match.start(1))
        if "//" not in text:
            return

        def shift(item: Found, kind: str, alt: str) -> Found:
            return Found(offsets[item.start], offsets[item.end], item.url, kind, alt)

        wanted = self.options.json_fields
        plain_path = re.sub(r"\[\d+\]", "", path)
        chosen = not wanted or any(fnmatch.fnmatchcase(candidate, pattern)
                                   for pattern in wanted for candidate in (key, path, plain_path))
        whole = text.strip()
        if re.fullmatch(r"(?:https?:)?//\S+", whole, re.I):
            start = text.index(whole)
            alt = next((json.loads(siblings[k]) for k in ALT_KEYS if k in siblings), "")
            target = self.found if chosen and not _not_an_image(whole) else self.other
            target.append(shift(Found(start, start + len(whole), whole, ""), "json value",
                                "" if "//" in alt else alt.strip()))
            return
        is_html = "![" not in text and re.search(r"<(img|source)\b", text, re.I)
        found, sweep = _scan_html(text) if is_html else _scan_markdown(text)
        (self.found if chosen else self.other).extend(
            shift(f, f"json {f.kind}", f.alt) for f in found)
        self.other += [shift(f, "other", "") for f in _sweep(sweep)]


def _not_an_image(url: str) -> bool:
    try:
        return bool(NOT_IMAGE_RE.search(urlsplit(url).path))
    except ValueError:
        return True


# --- public API ------------------------------------------------------------

def scan_text(text: str, kind: str, options: ScanConfig) -> tuple[list[Found], list[Found]]:
    """(image references, URLs in other positions), for every host."""
    if kind == "json":
        try:
            json.loads(text)
            scanner = _JsonScanner(text, options)
        except json.JSONDecodeError as exc:
            raise ScanError(f"Invalid JSON at line {exc.lineno}, column {exc.colno}: "
                            f"{exc.msg}") from None
        except RecursionError:
            raise ScanError("The JSON is nested too deeply.") from None
        found, other = scanner.found, scanner.other
    else:
        found, sweep = _scan_markdown(text) if kind == "markdown" else _scan_html(text)
        other = _sweep(sweep)
    found.sort(key=lambda f: f.start)
    starts, ends = [f.start for f in found], [f.end for f in found]

    def overlaps(item: Found) -> bool:
        i = bisect_right(starts, item.end - 1) - 1
        return i >= 0 and ends[i] > item.start

    return found, [o for o in other if not overlaps(o)]


def scan_document(doc: Document, allowed_hosts: list[str], options: ScanConfig) -> ScanResult:
    text = decode_document(doc.data).text
    found, other = scan_text(text, document_kind(doc.name), options)
    result = ScanResult()
    if options.include_other_positions:
        found, other = sorted(found + other, key=lambda f: f.start), []
    last_end = -1
    for item in found:
        key = source_key(item.url, allowed_hosts)
        if key and item.start >= last_end:
            result.occurrences.append(Occurrence(
                doc.doc_id, item.start, item.end, text[item.start:item.end], item.url, key,
                item.kind, item.alt))
            last_end = item.end
    for item in other:
        if source_key(item.url, allowed_hosts):
            result.skipped.append((doc.doc_id, item.url, "not an image reference"))
    return result
