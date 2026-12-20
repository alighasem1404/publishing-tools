"""Match source URLs to user-supplied files. Guesses are offered, never used."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from .models import ImageInfo, LocalFile
from .naming import MidjourneyRef, parse_midjourney


@dataclass
class ImportSession:
    """Download results kept between previews, so no host is asked twice."""

    images: dict[str, tuple[ImageInfo, str]] = field(default_factory=dict)  # key -> image, origin
    failures: dict[str, str] = field(default_factory=dict)


@dataclass
class Match:
    file: LocalFile | None = None
    candidates: list[str] = field(default_factory=list)
    note: str = ""


class LocalMatcher:
    def __init__(self, files: list[LocalFile], trust_export_index: bool):
        self.files = {f.file_id: f for f in files}
        self.trust = trust_export_index
        self.refs = {f.file_id: self._settle(parse_midjourney(f.file_id)) for f in files}

    def _settle(self, ref: MidjourneyRef | None) -> MidjourneyRef | None:
        """Read '..._2.png' as variation 0_2 only if the owner opted in."""
        if ref and self.trust and ref.loose_index and not ref.variant:
            return replace(ref, variant=f"0_{ref.loose_index}")
        return ref

    def match(self, source_key: str) -> Match:
        url_path = unquote(urlsplit(source_key).path)
        url_name = PurePosixPath(url_path).name.casefold()
        ref = parse_midjourney(url_path)
        if not ref:
            same = [i for i, f in self.files.items() if f.name.casefold() == url_name and url_name]
            return Match(candidates=same, note="A supplied file has the same name; confirm the "
                                               "match." if same else "")
        same_job = [i for i, r in self.refs.items() if r and r.job_id == ref.job_id]
        exact = [i for i in same_job if self.refs[i].variant == ref.variant
                 and (ref.variant or self.files[i].name.casefold() == url_name)]
        if len(exact) > 1:
            # 0_1.png and 0_1_384_N.webp are sizes of one variation.
            same_name = [i for i in exact if self.files[i].name.casefold() == url_name]
            exact = same_name if len(same_name) == 1 else exact
        if len(exact) == 1 or (exact and self._identical(exact)):
            return Match(self.files[exact[0]])
        if exact:
            return Match(candidates=exact, note="Several supplied files fit this image; choose one.")
        if same_job:
            return Match(candidates=same_job, note="Supplied files come from the same Midjourney "
                                                   "job, but the variation is unclear; choose one.")
        return Match()

    def _identical(self, ids: list[str]) -> bool:
        first = self.files[ids[0]].read()
        return all(self.files[i].read() == first for i in ids[1:])
