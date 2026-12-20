"""Name lists: one box of links, one box of names, paired line by line."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .naming import parse_midjourney
from .scanner import source_key

LINK_RE = re.compile(r"(?:https?:)?//[^\s<>\"'`|)\]]+", re.I)


@dataclass
class NameList:
    pairs: list[tuple[str, str]] = field(default_factory=list)  # (link, name)
    spare_names: list[str] = field(default_factory=list)  # names with no link beside them
    bare_links: list[str] = field(default_factory=list)  # links with no name beside them
    problem: str | None = None


@dataclass
class NameMatch:
    names: dict[str, str]  # source key -> name
    unnamed: list[str]  # source keys in the book without a name
    left_over: list[str]  # names whose link is not in the book


def parse_name_list(links_text: str, names_text: str) -> NameList:
    """Pair line 1 with line 1, and so on.

    When both boxes have the same number of lines, an empty line on one side
    is a gap and keeps its place. Otherwise empty lines are treated as spacing.
    """
    links = [line.strip() for line in links_text.strip("\r\n").splitlines()]
    names = [line.strip() for line in names_text.strip("\r\n").splitlines()]
    if len(links) != len(names):
        links, names = [x for x in links if x], [x for x in names if x]
        if len(links) != len(names):
            return NameList(problem=f"There are {len(links)} links and {len(names)} names. "
                                    "Each link needs one name on the same line.")
    out, owner = NameList(), {}
    for link, name in zip(links, names):
        found = LINK_RE.search(link)
        link = found.group() if found else link
        if link and name:
            other = owner.setdefault(name.casefold(), link)
            if other != link:
                return NameList(problem=f"The name '{name}' is used for two different links. "
                                        "Give each link its own name.")
            out.pairs.append((link, name))
        elif name:
            out.spare_names.append(name)
        elif link:
            out.bare_links.append(link)
    return out


def _image_id(url: str) -> tuple[str, str] | None:
    """Midjourney job and variation: the same image in any size or format."""
    ref = parse_midjourney(urlsplit(url).path)
    return (ref.job_id, ref.variant) if ref and ref.variant else None


def match_names(keys: list[str], listed: NameList, hosts: list[str]) -> NameMatch:
    """Give each link of the book its name from the list.

    A link matches when it is the same address, or the same Midjourney job and
    variation. Everything else is left for the user to decide.
    """
    by_key: dict[str, str] = {}
    by_id: dict[tuple[str, str], set[str]] = {}
    for link, name in listed.pairs:
        key = source_key(link, hosts)
        if key:
            by_key.setdefault(key, name)
            if image := _image_id(key):
                by_id.setdefault(image, set()).add(name)
    names, unnamed = {}, []
    for key in keys:
        same_image = by_id.get(_image_id(key) or ("", ""), set())
        if key in by_key:
            names[key] = by_key[key]
        elif len(same_image) == 1:
            names[key] = next(iter(same_image))
        else:
            unnamed.append(key)
    used = {n.casefold() for n in names.values()}
    every = [name for _, name in listed.pairs] + listed.spare_names
    left = [n for n in dict.fromkeys(every) if n.casefold() not in used]
    return NameMatch(names, unnamed, left)
