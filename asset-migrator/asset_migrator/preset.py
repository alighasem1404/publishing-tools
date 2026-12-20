"""The image repository this copy of the app is made for.

Every image link has the form
https://github.com/fabfictionrpg/paging/blob/main/<project>/<file>?raw=true
so the app only asks for a GitHub sign-in and, with each book, the project.
"""

from __future__ import annotations

from .config import Config

REPOSITORY = "fabfictionrpg/paging"
BRANCH = "main"


def preset_config(workspace: str) -> Config:
    cfg = Config(workspace=workspace)
    repo, urls = cfg.repository, cfg.urls
    repo.remote = f"https://github.com/{REPOSITORY}.git"
    repo.base_branch = repo.work_branch = BRANCH
    repo.branch_mode, repo.push_enabled = "direct", True
    urls.mode, urls.raw_repository = "github_blob", REPOSITORY
    urls.redirect_hosts = ["raw.githubusercontent.com"]
    cfg.naming.keep_names = True
    return cfg


def is_preset(cfg: Config) -> bool:
    return cfg.urls.mode == "github_blob" and cfg.urls.raw_repository == REPOSITORY
