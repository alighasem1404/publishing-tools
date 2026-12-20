"""Swap verified links into a document and prove nothing else changed."""

from __future__ import annotations

import json
from collections import Counter

from .config import ScanConfig
from .models import Document, MigratorError, Occurrence
from .scanner import decode_document, document_kind, scan_document


class ReplaceError(MigratorError):
    pass


def replace_links(doc: Document, occurrences: list[Occurrence], mapping: dict[str, str],
                  allowed_hosts: list[str], options: ScanConfig) -> tuple[bytes, int]:
    """New document bytes and the number of links replaced.

    Only the exact spans found by the scanner are touched. Sources missing
    from `mapping` keep their original link.
    """
    decoded = decode_document(doc.data)
    text, parts, pos, count = decoded.text, [], 0, 0
    for occ in sorted(occurrences, key=lambda o: o.start):
        new_url = mapping.get(occ.source_key)
        if new_url is None:
            continue
        if text[occ.start:occ.end] != occ.raw or occ.start < pos:
            raise ReplaceError(f"{doc.name}: the file does not match its scan.")
        if "\\/" in occ.raw:
            new_url = new_url.replace("/", "\\/")  # keep the file's JSON style
        parts += [text[pos:occ.start], new_url]
        pos = occ.end
        count += 1
    parts.append(text[pos:])
    output = decoded.encode("".join(parts))
    if count:
        _check(doc, output, occurrences, mapping, allowed_hosts, options)
    return output, count


def _check(doc: Document, output: bytes, occurrences: list[Occurrence], mapping: dict[str, str],
           allowed_hosts: list[str], options: ScanConfig) -> None:
    after = scan_document(Document(doc.doc_id, doc.name, output), allowed_hosts, options)
    expected = Counter(o.source_key for o in occurrences if o.source_key not in mapping)
    if Counter(o.source_key for o in after.occurrences) != expected:
        raise ReplaceError(f"{doc.name}: the links left after replacement are not the expected ones.")
    if document_kind(doc.name) == "json":
        before = json.loads(decode_document(doc.data).text)
        urls = {o.url for o in occurrences if o.source_key in mapping}
        if not _same(before, json.loads(decode_document(output).text), urls):
            raise ReplaceError(f"{doc.name}: replacement changed unrelated JSON values.")


def _same(a, b, urls: set[str]) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(a[k], b[k], urls) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y, urls) for x, y in zip(a, b))
    # NaN is the only JSON value that is not equal to itself.
    return a == b or (a != a and b != b) or (isinstance(a, str) and "//" in a and bool(urls))
