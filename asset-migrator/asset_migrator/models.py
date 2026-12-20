"""Plain data types shared by every stage of the engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


class MigratorError(Exception):
    """An expected failure with a message that is safe to show the user."""


class Cancelled(MigratorError):
    pass


class Status:
    DISCOVERED = "discovered"
    IMPORTED = "imported"
    REUSED = "reused"
    PLANNED = "planned"
    COMMITTED = "committed"
    PUSHED = "pushed"
    PENDING = "pending_deployment"
    VERIFIED = "verified"
    REPLACED = "replaced"
    FAILED = "failed"


@dataclass
class Document:
    """One content file. `data` is never modified."""

    doc_id: str
    name: str
    data: bytes
    repo_path: str | None = None  # location inside the repository, when known


@dataclass(frozen=True)
class Occurrence:
    """One image reference, as a character span of the decoded document."""

    doc_id: str
    start: int
    end: int
    raw: str
    url: str
    source_key: str
    kind: str
    alt: str = ""


@dataclass
class ScanResult:
    occurrences: list[Occurrence] = field(default_factory=list)
    # Approved-host URLs that were seen but left alone, as (doc_id, url, reason)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ImageInfo:
    sha256: str
    format: str
    ext: str
    width: int
    height: int
    size: int


@dataclass
class LocalFile:
    """A user-supplied image. Bytes are read only when needed."""

    file_id: str  # unique, human readable (path inside the folder or ZIP)
    name: str
    size: int
    read: Callable[[], bytes] = field(repr=False, default=lambda: b"")


@dataclass
class PlanItem:
    """What will happen to one distinct source URL."""

    source_key: str
    occurrences: list[Occurrence]
    status: str = Status.DISCOVERED
    image: ImageInfo | None = None
    origin: str = ""  # local file, download, or earlier migration
    local_name: str = ""  # name of the matched local file, if any
    group: str | None = None  # key into Plan.assets
    candidates: list[str] = field(default_factory=list)  # LocalFile ids to choose from
    notes: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class PlanAsset:
    """One file in the repository. Several sources may share it."""

    group: str
    image: ImageInfo
    filename: str
    path: str
    strategy: str
    is_new: bool
    duplicate: str  # new | already migrated | already in repository
    status: str = Status.PLANNED
    blob: str | None = None
    commit: str | None = None
    urls: dict[str, str] = field(default_factory=dict)  # doc_id -> destination URL
    notes: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class Plan:
    run_id: str
    run_date: str
    documents: list[Document]
    scan: ScanResult
    items: list[PlanItem]
    assets: dict[str, PlanAsset]
    naming: dict
    overrides: dict[str, str]
    base_commit: str
    names: dict[str, str] = field(default_factory=dict)  # name list: source key -> name
    warnings: list[str] = field(default_factory=list)

    @property
    def ready(self) -> list[PlanItem]:
        return [i for i in self.items if i.group]

    @property
    def unresolved(self) -> list[PlanItem]:
        return [i for i in self.items if not i.group]


@dataclass
class DocumentResult:
    doc_id: str
    name: str
    output_path: str
    replaced: int
    remaining: int
    candidate_path: str | None = None
    repo_path: str | None = None
    commit: str | None = None
    error: str | None = None

    @property
    def ready(self) -> bool:
        return self.remaining == 0 and self.error is None


@dataclass
class RunResult:
    run_id: str
    status: str  # complete | partial | failed | cancelled
    documents: list[DocumentResult]
    plan: Plan
    branch: str | None = None
    asset_commit: str | None = None
    content_commit: str | None = None
    pushed: bool = False
    compare_url: str | None = None
    errors: list[str] = field(default_factory=list)
    output_dir: str = ""
    report: dict = field(default_factory=dict)
