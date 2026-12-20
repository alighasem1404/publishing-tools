"""Configuration schema, validation, loading and saving.

Nothing about the owner's repository is assumed: required values default to
None and are reported by `problems()` until they are supplied.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import yaml

from .models import MigratorError

PROTECTED_BRANCHES = {"main", "master", "production", "gh-pages"}


class ConfigError(MigratorError):
    pass


@dataclass
class RepositoryConfig:
    local_clone: str | None = None
    remote: str | None = None
    remote_name: str = "origin"
    base_branch: str | None = None
    branch_mode: str = "dedicated"  # dedicated | direct (add images straight to base_branch)
    work_branch: str = "asset-migrator/migration"
    assets_dir: str | None = None
    push_enabled: bool = False
    commit_content: bool = False


@dataclass
class UrlConfig:
    mode: str | None = None  # public_base | relative | raw_github | github_blob
    public_base: str | None = None
    public_base_maps_to: str | None = None  # assets_dir | repo_root
    relative_to: str = "content_file"  # content_file | site_root
    site_root_dir: str = ""
    raw_repository: str | None = None  # owner/name
    raw_ref: str = "commit"  # commit | branch
    verify_destination: bool = True
    verify_attempts: int = 3
    verify_wait_seconds: float = 10.0
    allow_rewritten_bytes: bool = False
    redirect_hosts: list[str] = field(default_factory=list)


@dataclass
class SourceConfig:
    allowed_hosts: list[str] = field(default_factory=lambda: ["cdn.midjourney.com"])
    direct_download_hosts: list[str] = field(default_factory=list)
    trust_export_index: bool = False


@dataclass
class ScanConfig:
    include_other_positions: bool = False
    json_fields: list[str] = field(default_factory=list)


@dataclass
class NamingConfig:
    strategy: str | None = None
    prefix: str | None = None
    template: str | None = None
    start_index: int = 1
    padding: int = 3
    separator: str = "-"
    lowercase: bool = True
    max_stem_length: int = 100
    keep_names: bool = False  # names the user gave keep their capitals and spaces
    unicode: str = "transliterate"  # transliterate | keep
    missing_fallback: str = "document_sequence"
    hash_length: int = 12
    collision_policy: str = "hash_suffix"  # hash_suffix | next_number | manual
    deduplicate_by_hash: bool = True


@dataclass
class LimitConfig:
    max_image_bytes: int = 50_000_000
    max_pixels: int = 100_000_000
    max_document_bytes: int = 20_000_000
    max_archive_entries: int = 50_000
    max_archive_bytes: int = 20_000_000_000
    timeout_seconds: float = 20.0
    download_deadline_seconds: float = 120.0
    retries: int = 2
    concurrency: int = 3


@dataclass
class AiConfig:
    provider: str = "none"


@dataclass
class Config:
    repository: RepositoryConfig = field(default_factory=RepositoryConfig)
    urls: UrlConfig = field(default_factory=UrlConfig)
    sources: SourceConfig = field(default_factory=SourceConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    naming: NamingConfig = field(default_factory=NamingConfig)
    limits: LimitConfig = field(default_factory=LimitConfig)
    ai: AiConfig = field(default_factory=AiConfig)
    workspace: str = "workspace"

    def to_dict(self) -> dict:
        return asdict(self)

    def problems(self, *, need_repository: bool = True, need_naming: bool = True) -> list[str]:
        """Every reason this configuration cannot be used yet."""
        out = _source_problems(self)
        if need_repository:
            out += _repository_problems(self.repository)
            out += _url_problems(self)
        if need_naming:
            from .naming import naming_problems

            out += naming_problems(self.naming)
        if self.ai.provider != "none":
            out.append("ai.provider: no AI provider is implemented; use 'none'.")
        for name in ("max_image_bytes", "max_pixels", "max_document_bytes", "concurrency",
                     "timeout_seconds", "max_archive_entries", "max_archive_bytes",
                     "download_deadline_seconds"):
            if getattr(self.limits, name) <= 0:
                out.append(f"limits.{name} must be greater than zero.")
        if not 0 <= self.limits.retries <= 5:
            out.append("limits.retries must be between 0 and 5.")
        return out

    def require(self, **kwargs) -> None:
        found = self.problems(**kwargs)
        if found:
            raise ConfigError("Settings need attention:\n- " + "\n- ".join(found))


HOST_RE = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]{2,}$")


def _host_problems(label: str, hosts: list[str]) -> list[str]:
    return [f"{label}: {h!r} is not a plain host name such as cdn.example.com."
            for h in hosts if not HOST_RE.match(h)]


def host_allowed(host: str | None, patterns: list[str]) -> bool:
    """Exact host match. A leading '*.' opts in to subdomains."""
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(host == p or (p.startswith("*.") and host.endswith(p[1:])) for p in patterns)


def _source_problems(cfg: Config) -> list[str]:
    src = cfg.sources
    out = _host_problems("sources.allowed_hosts", src.allowed_hosts)
    out += _host_problems("sources.direct_download_hosts", src.direct_download_hosts)
    if not src.allowed_hosts:
        out.append("sources.allowed_hosts: add at least one source host.")
    for host in src.direct_download_hosts:
        if host not in src.allowed_hosts:
            out.append(f"sources.direct_download_hosts: {host} must also be an allowed host.")
    return out


def relative_path_problem(value: str) -> str | None:
    """Why `value` is not a safe path inside a repository, or None."""
    if not value or value.strip() != value:
        return "is empty or has surrounding spaces"
    if "\\" in value or ":" in value or value.startswith(("/", "-")):
        return "must be a relative path with forward slashes"
    if any(ord(c) < 32 for c in value):
        return "contains control characters"
    if any(p in ("", "..", ".") or p.lower() == ".git" for p in value.split("/")):
        return "must stay inside the repository"
    if any(p.endswith((".", " ")) for p in PurePosixPath(value).parts):
        return "contains an invalid folder name"
    return None


def remote_problem(value: str) -> str | None:
    if value.startswith("-") or "::" in value or any(ord(c) < 32 for c in value):
        return "is not an accepted Git address"
    if "://" in value:
        parts = urlsplit(value)
        if parts.scheme not in ("https", "ssh", "file"):
            return "must use https or ssh"
        if parts.password or (parts.scheme == "https" and parts.username):
            return "must not contain credentials; use your Git credential helper"
    return None


def branch_ok(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", name)) and not (
        ".." in name or "//" in name or name.endswith(("/", ".", ".lock")) or "/." in name)


def _repository_problems(repo: RepositoryConfig) -> list[str]:
    out = []
    if bool(repo.local_clone) == bool(repo.remote):
        out.append("repository: set either local_clone or remote (exactly one).")
    if repo.local_clone and not Path(repo.local_clone).is_dir():
        out.append(f"repository.local_clone: folder not found: {repo.local_clone}")
    if repo.remote and (why := remote_problem(repo.remote)):
        out.append(f"repository.remote {why}.")
    if not repo.base_branch:
        out.append("repository.base_branch: choose the base branch.")
    direct = repo.branch_mode == "direct"
    if repo.branch_mode not in ("dedicated", "direct"):
        out.append("repository.branch_mode: use dedicated or direct.")
    if direct and (repo.work_branch != repo.base_branch or not repo.remote or not repo.push_enabled
                   or repo.commit_content):
        out.append("repository.branch_mode: direct needs a remote address, push_enabled, the same name "
                   "for both branches, and commit_content off.")
    for label, branch in (("base_branch", repo.base_branch), ("work_branch", repo.work_branch)):
        if branch and not branch_ok(branch):
            out.append(f"repository.{label}: {branch!r} is not a valid branch name.")
    if not repo.work_branch:
        out.append("repository.work_branch: choose a migration branch name.")
    elif not direct and (repo.work_branch == repo.base_branch or repo.work_branch.lower() in PROTECTED_BRANCHES):
        out.append("repository.work_branch: must be a separate branch, not the base or a "
                   "production branch.")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", repo.remote_name or ""):
        out.append("repository.remote_name is not valid.")
    if not repo.assets_dir:
        out.append("repository.assets_dir: choose the folder for images.")
    elif why := relative_path_problem(repo.assets_dir):
        out.append(f"repository.assets_dir {why}.")
    return out


def _url_problems(cfg: Config) -> list[str]:
    urls, out = cfg.urls, []
    if urls.mode not in ("public_base", "relative", "raw_github", "github_blob"):
        return ["urls.mode: choose public_base, relative, raw_github or github_blob."]
    if urls.mode == "public_base":
        base = urls.public_base or ""
        try:
            parts = urlsplit(base)
            host = parts.hostname
        except ValueError:
            parts, host = urlsplit(""), None
        if parts.scheme != "https" or not host:
            out.append("urls.public_base: enter the full https:// address of the images.")
        elif parts.query or parts.fragment or parts.username or re.search(r"[\s\"'<>\\()]", base):
            out.append("urls.public_base: use a plain address without a query, login or quotes.")
        elif host == "github.com":
            out.append("urls.public_base: github.com pages are not image addresses; use the "
                       "address your site serves images from.")
        elif host_allowed(host, cfg.sources.allowed_hosts):
            out.append("urls.public_base: the destination host is also a source host.")
        if urls.public_base_maps_to not in ("assets_dir", "repo_root"):
            out.append("urls.public_base_maps_to: say whether the address points at the "
                       "assets folder (assets_dir) or the repository root (repo_root).")
    if urls.mode == "relative":
        if urls.relative_to not in ("content_file", "site_root"):
            out.append("urls.relative_to: use content_file or site_root.")
        root = urls.site_root_dir
        if urls.relative_to == "site_root" and root:
            if why := relative_path_problem(root):
                out.append(f"urls.site_root_dir {why}.")
            elif cfg.repository.assets_dir and not f"{cfg.repository.assets_dir}/".startswith(f"{root}/"):
                out.append("urls.site_root_dir: the assets folder must be inside the site root.")
    if urls.mode in ("raw_github", "github_blob"):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", urls.raw_repository or ""):
            out.append("urls.raw_repository: use owner/name.")
        if urls.raw_ref not in ("commit", "branch"):
            out.append("urls.raw_ref: use commit or branch.")
    if not 1 <= urls.verify_attempts <= 20 or not 0 <= urls.verify_wait_seconds <= 300:
        out.append("urls: verify_attempts must be 1-20 and verify_wait_seconds 0-300.")
    out += _host_problems("urls.redirect_hosts", urls.redirect_hosts)
    return out


def _build(cls, data, where: str):
    if not isinstance(data, dict):
        raise ConfigError(f"{where or 'Settings'}: expected a group of settings.")
    unknown = {str(k) for k in data} - {f.name for f in fields(cls)}
    if unknown:
        raise ConfigError(f"Unknown setting in {where or 'the settings file'}: {', '.join(sorted(unknown))}")
    default, values = cls(), {}
    for key, value in data.items():
        current = getattr(default, key)
        label = f"{where}.{key}".lstrip(".")
        if hasattr(current, "__dataclass_fields__"):
            values[key] = _build(type(current), value or {}, label)
            continue
        if value is None:
            if current is not None:
                raise ConfigError(f"{label}: a value is required.")
        elif isinstance(current, bool):
            if not isinstance(value, bool):
                raise ConfigError(f"{label}: use true or false.")
        elif isinstance(current, (int, float)):
            accepted = int if isinstance(current, int) else (int, float)
            if isinstance(value, bool) or not isinstance(value, accepted):
                raise ConfigError(f"{label}: expected a number.")
        elif isinstance(current, list):
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{label}: expected a list of text values.")
            if key.endswith("hosts"):
                value = [v.strip().lower().rstrip(".") for v in value if v.strip()]
        elif not isinstance(value, str):
            raise ConfigError(f"{label}: expected text.")
        values[key] = value
    return cls(**values)


def config_from_dict(data: dict | None) -> Config:
    cfg = _build(Config, data or {}, "")
    for holder, name in ((cfg.repository, "assets_dir"), (cfg.urls, "site_root_dir")):
        value = getattr(holder, name)
        if value:
            setattr(holder, name, value.strip().rstrip("/"))
    return cfg


def load_config(path: str | Path) -> Config:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Settings file not found: {path}") from None
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Settings file is not valid YAML: {exc}") from None
    cfg = config_from_dict(data)
    # Relative paths in the file are relative to the file, not the shell.
    base = path.resolve().parent
    cfg.workspace = str((base / cfg.workspace).resolve())
    if cfg.repository.local_clone:
        clone = Path(cfg.repository.local_clone).expanduser()
        cfg.repository.local_clone = str((base / clone).resolve())
    return cfg


def save_config(cfg: Config, path: str | Path) -> None:
    text = "# Asset Migrator settings. Never put tokens or passwords here.\n"
    text += yaml.safe_dump(cfg.to_dict(), sort_keys=False, allow_unicode=True)
    atomic_write(Path(path), text.encode("utf-8"))


def atomic_write(path: Path, data: bytes) -> None:
    """Write a whole file or nothing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # Windows: a virus scanner may hold the file briefly
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
