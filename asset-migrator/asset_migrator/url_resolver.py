"""Build destination links and check that they really serve the image."""

from __future__ import annotations

import posixpath
from urllib.parse import quote, urlsplit

from .config import Config
from .models import Document, ImageInfo, MigratorError
from .providers.http_source import HttpFetcher
from .validator import validate_image

COMMIT_PLACEHOLDER = "COMMIT"


def _quote(path: str) -> str:
    # Nothing left unescaped is special in Markdown, HTML, JSON or srcset.
    return "/".join(quote(part, safe="-_.~") for part in path.split("/"))


class UrlResolver:
    def __init__(self, cfg: Config, fetcher: HttpFetcher):
        self.cfg, self.fetcher = cfg, fetcher

    @property
    def is_relative(self) -> bool:
        return self.cfg.urls.mode == "relative"

    @property
    def needs_content_location(self) -> bool:
        return self.is_relative and self.cfg.urls.relative_to == "content_file"

    def url_for(self, asset_path: str, doc: Document, commit: str = COMMIT_PLACEHOLDER) -> str:
        urls, repo = self.cfg.urls, self.cfg.repository
        if urls.mode == "public_base":
            path = asset_path
            if urls.public_base_maps_to == "assets_dir":
                path = asset_path.removeprefix(f"{repo.assets_dir}/")
            return f"{urls.public_base.rstrip('/')}/{_quote(path)}"
        if urls.mode == "raw_github":
            ref = commit if urls.raw_ref == "commit" else repo.work_branch
            return f"https://raw.githubusercontent.com/{urls.raw_repository}/{_quote(ref)}/{_quote(asset_path)}"
        if urls.mode == "github_blob":
            return (f"https://github.com/{urls.raw_repository}/blob/{_quote(repo.work_branch)}/"
                    f"{_quote(asset_path)}?raw=true")
        if urls.relative_to == "site_root":
            root = urls.site_root_dir
            return "/" + _quote(asset_path.removeprefix(f"{root}/") if root else asset_path)
        if not doc.repo_path:
            raise MigratorError(f"{doc.name}: enter where this file is in the repository, so a "
                                "relative link can be worked out.")
        return _quote(posixpath.relpath(asset_path, posixpath.dirname(doc.repo_path) or "."))

    def verify(self, url: str, image: ImageInfo) -> str:
        """Fetch the public URL and compare it. Returns a note; raises if unverified."""
        hosts = [urlsplit(url).hostname or "", *self.cfg.urls.redirect_hosts]
        fetched = self.fetcher.get(url, hosts)
        served = validate_image(fetched.data, self.cfg.limits, fetched.content_type)
        if served.sha256 == image.sha256:
            return "public link serves the identical file"
        if self.cfg.urls.allow_rewritten_bytes:
            return (f"public link serves a {served.format} image, but the host changed the file, so "
                    "an exact match was not checked")
        raise MigratorError("The public link serves a different image file.")
