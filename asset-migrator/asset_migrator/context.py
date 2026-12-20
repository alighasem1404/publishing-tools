"""Where an image sits in a document, in words a reader can check."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .models import Occurrence

HEADING_RE = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.+?)[ \t#]*$|<h[1-6][^>]*>(.*?)</h[1-6]>", re.I | re.M)
NOISE_RE = re.compile(r"(?m:^\s{0,3}\[[^\]]+\]:.*$)|!?\[([^\]]*)\]\([^)]*\)|<[^>]*>|(?:https?:)?//[^\s\"')>]+|\\[nrt\"]|[#*`|{}\[\]<>\"_~]+")


@dataclass
class Place:
    line: int
    heading: str
    before: str
    after: str


def _plain(text: str) -> str:
    return " ".join(NOISE_RE.sub(lambda m: f" {m.group(1) or ''} ", text).split())


def _where_used(text: str, occ: Occurrence) -> Occurrence:
    """Markdown can define a link far from the image, as [label]: address."""
    line = text.rfind("\n", 0, occ.start) + 1
    label = re.match(r"\s{0,3}\[([^\]]+)\]:", text[line:occ.start])
    used = label and re.search(rf"!\[[^\]]*\]\[{re.escape(label[1])}\]|!\[{re.escape(label[1])}\](?:\[\])?", text, re.I)
    return replace(occ, start=used.start() + 2, end=used.end() - 1) if used else occ


def place_of(text: str, occ: Occurrence, words: int = 14) -> Place:
    """Line, nearest heading above, and the words on both sides of an image."""
    at = _where_used(text, occ)
    headings = list(HEADING_RE.finditer(text, 0, at.start))
    heading = _plain(headings[-1].group(1) or headings[-1].group(2) or "") if headings else ""
    # Cut away the rest of the image tag itself.
    start = max(text.rfind("![", 0, at.start), text.rfind("<img", 0, at.start), text.rfind("\n", 0, at.start) + 1)
    ends = [i for i in (text.find(")", at.end), text.find(">", at.end), text.find("\n", at.end), text.find("]", at.end)) if i >= 0]
    end = min(ends) + 1 if ends else len(text)
    before = _plain(text[max(0, start - 600):start]).split()[-words:]
    after = _plain(text[end:end + 600]).split()[:words]
    return Place(text.count("\n", 0, at.start) + 1, heading, " ".join(before), " ".join(after))
