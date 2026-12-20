"""Read a Homebrewery document so it can be shown as pages.

Only a copy made for the screen is changed here: every image link that is
being moved becomes a marker that the viewer swaps for the chosen image.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .models import Document, Occurrence
from .scanner import decode_document, document_kind

VIEWER = Path(__file__).parent / "preview"  # built by preview-src/build.mjs
MARKER = "https://preview.invalid/{}"
MARKER_RE = re.compile(r"https://preview\.invalid/(\d+)\b")
THEMES = ("5ePHB", "5eDMG", "Journal", "UnearthedArcana", "Blank")
BREW_FIELDS = {"renderer", "theme", "style", "shareId", "editId"}
SECTION_END = "\n```\n"


@dataclass
class Book:
    text: str
    style: str = ""
    renderer: str = "V3"  # V3 | legacy
    theme: str = "5ePHB"
    lang: str = "en"
    note: str = ""

    def shown(self) -> set[int]:
        """Numbers of the images this view contains."""
        return {int(n) for n in MARKER_RE.findall(self.text)}


def read_book(doc: Document, numbered: list[tuple[Occurrence, int]]) -> Book | None:
    """The pages of one document, or None when it is not a Homebrewery format."""
    kind = document_kind(doc.name)
    if kind == "html":
        return None
    text, parts, pos = decode_document(doc.data).text, [], 0
    for occ, number in sorted(numbered, key=lambda pair: pair[0].start):
        parts += [text[pos:occ.start], MARKER.format(number)]
        pos = occ.end
    text = "".join([*parts, text[pos:]])
    fields: dict = {}
    if kind == "json":
        fields = _find_brew(json.loads(text))
        text = fields["text"]
        if not text.strip():
            return None
    text = text.replace("\r\n", "\n")
    header, text = _section(text, "```metadata\n")
    style, text = _section(text, "```css\n")
    if header:
        try:
            loaded = yaml.safe_load(header)
        except yaml.YAMLError:
            loaded = None
        if isinstance(loaded, dict):
            fields = {**fields, **loaded}
    return _book(text, "\n".join(s for s in (_text(fields.get("style")), style) if s), fields)


def _book(text: str, style: str, fields: dict) -> Book:
    renderer = _text(fields.get("renderer"))
    if renderer:
        renderer = "legacy" if renderer.lower() == "legacy" else "V3"
    else:
        renderer = _guess_renderer(text)
    theme, note = _text(fields.get("theme")) or "5ePHB", ""
    if theme not in THEMES:
        theme, note = "5ePHB", "This book uses its own Homebrewery theme. It is shown here with the standard look."
    return Book(text, style, renderer, theme, _text(fields.get("lang")) or "en", note)


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _section(text: str, opening: str) -> tuple[str, str]:
    """(content, rest) of a block The Homebrewery writes at the top of a file."""
    end = text.find(SECTION_END, len(opening) - 1) if text.startswith(opening) else -1
    if end < 0:
        return "", text
    return text[len(opening):end], text[end + len(SECTION_END):].removeprefix("\n")


def _guess_renderer(text: str) -> str:
    if "{{" in text or re.search(r"^\\column", text, re.M):
        return "V3"
    old = re.search(r"<div\s+class=|^```\s*\n+```\s*$|^\\page[^\S\n]*\S", text, re.M)
    return "legacy" if old else "V3"


def _find_brew(value) -> dict:
    """The object that holds the book, wherever it sits in the JSON."""
    best: dict = {}

    def look(node) -> None:
        nonlocal best
        if isinstance(node, dict):
            if isinstance(node.get("text"), str) and len(node["text"]) > len(best.get("text", "")):
                best = node
            for child in node.values():
                look(child)
        elif isinstance(node, list):
            for child in node:
                look(child)

    look(value)
    pieces = _long_texts(value)
    if best and (len(pieces) < 2 or best.keys() & BREW_FIELDS or best["text"].startswith(("```metadata", "```css"))):
        return best
    # Not one book text, so show every written part as a page of its own.
    return {"text": "\n\\page\n".join(pieces), **({"renderer": "V3"} if pieces else {})}


def _long_texts(node) -> list[str]:
    if isinstance(node, str):
        return [node] if "\n" in node or "![" in node or "<img" in node else []
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    return [text for child in children for text in _long_texts(child)]
