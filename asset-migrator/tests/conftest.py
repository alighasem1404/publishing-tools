"""Shared helpers. No test touches the network or a real repository."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from PIL import Image

from asset_migrator.config import Config, LimitConfig
from asset_migrator.pipeline import Migrator
from asset_migrator.providers.http_source import HttpFetcher

JOB = "a1b2c3d4-1111-4222-8333-444455556666"
JOB2 = "b2c3d4e5-1111-4222-8333-444455556666"
MJ = f"https://cdn.midjourney.com/{JOB}/0_1.png"
MJ2 = f"https://cdn.midjourney.com/{JOB2}/0_2.png"
FIXTURES = Path(__file__).parent / "fixtures"


def image(color="red", fmt="PNG", size=(8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt)
    return buffer.getvalue()


def git(path, *args) -> str:
    return subprocess.run(["git", *args], cwd=path, check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path_factory, monkeypatch):
    """Ignore the developer's own Git settings."""
    home = tmp_path_factory.mktemp("home")
    (home / "gitconfig").write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repos(tmp_path):
    """A bare 'remote' and a clone of it, with one image and one page."""
    remote, clone = tmp_path / "remote.git", tmp_path / "clone"
    git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", str(remote), str(clone))
    git(clone, "checkout", "-B", "main")
    (clone / "assets/img").mkdir(parents=True)
    (clone / "assets/img/existing.png").write_bytes(image("blue"))
    (clone / "content").mkdir()
    (clone / "content/home.md").write_bytes(f"# Home\n\n![Castle]({MJ})\n".encode())
    git(clone, "add", ".")
    git(clone, "commit", "-m", "start")
    git(clone, "push", "-u", "origin", "main")
    return remote, clone


@pytest.fixture
def cfg(repos, tmp_path) -> Config:
    """Relative-link configuration with pushing on."""
    config = Config(workspace=str(tmp_path / "workspace"))
    config.repository.local_clone = str(repos[1])
    config.repository.base_branch = "main"
    config.repository.assets_dir = "assets/img"
    config.repository.push_enabled = True
    config.urls.mode = "relative"
    config.urls.verify_wait_seconds = 0
    config.naming.strategy = "document_sequence"
    return config


class FakeWeb:
    """Programmable HTTPS server: url -> response or list of responses."""

    def __init__(self):
        self.pages: dict[str, object] = {}
        self.calls: list[str] = []
        self.default = httpx.Response(404)
        self.addresses: dict[str, list[str]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "93.184.216.34", "must connect to the checked address"
        url = f"https://{request.headers['host']}{request.url.raw_path.decode()}"
        self.calls.append(url)
        page = self.pages.get(url, self.default)
        if isinstance(page, list):
            page = page.pop(0) if len(page) > 1 else page[0]
        if isinstance(page, Exception):
            raise page
        if callable(page):
            return page(request)
        return httpx.Response(page.status_code, headers=page.headers, content=page.content)

    def fetcher(self, limits: LimitConfig | None = None) -> HttpFetcher:
        return HttpFetcher(limits or LimitConfig(), transport=httpx.MockTransport(self.handler),
                           resolver=lambda host: self.addresses.get(host, ["93.184.216.34"]),
                           sleep=lambda seconds: None)


def served(data: bytes, content_type="image/png", status=200, **headers) -> httpx.Response:
    return httpx.Response(status, headers={"content-type": content_type, **headers}, content=data)


@pytest.fixture
def web():
    return FakeWeb()


@pytest.fixture
def engine(cfg, web):
    def make(**kwargs) -> Migrator:
        return Migrator(cfg, fetcher=web.fetcher(cfg.limits), **kwargs)

    return make


needs_symlinks = pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
