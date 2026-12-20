"""Simple setup: work out every setting from one image link that already works."""

from __future__ import annotations

import copy
import re
import secrets
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from .config import Config, remote_problem
from .git_sync import GitError, GitRepo
from .models import MigratorError


class NeedRepository(MigratorError):
    """The link does not reveal its repository, so the user must give it."""


@dataclass
class LinkParts:
    repository: str | None  # owner/name on GitHub
    rest: str  # path after the repository, possibly starting with a branch
    style: str  # raw | page | pages | site


def read_link(link: str) -> LinkParts:
    try:
        parts = urlsplit(link.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        parts, host = urlsplit(""), ""
    path = unquote(parts.path).strip("/")
    if parts.scheme != "https" or not host or not path:
        raise MigratorError("Paste the full link of one image, starting with https://")
    if "token=" in parts.query:
        raise MigratorError("This link contains a private access token, so the repository is private and its "
                            "image links will not work for other people. Use a public link.")
    names = path.split("/")
    if host == "raw.githubusercontent.com" and len(names) >= 4:
        return LinkParts("/".join(names[:2]), "/".join(names[2:]).removeprefix("refs/heads/"), "raw")
    if host == "github.com" and len(names) >= 5 and names[2] in ("blob", "raw"):
        return LinkParts("/".join(names[:2]), "/".join(names[3:]).removeprefix("refs/heads/"), "page")
    if host.endswith(".github.io"):
        owner = host.removesuffix(".github.io")
        return LinkParts(f"{owner}/{names[0]}" if len(names) > 1 else f"{owner}/{host}", path, "pages")
    return LinkParts(None, path, "site")


def repository_address(text: str) -> str:
    """Accept owner/name, a GitHub page address or a Git address."""
    text = text.strip().strip('"')
    if re.fullmatch(r"[\w.-]+/[\w.-]+", text):
        return f"https://github.com/{text}.git"
    match = re.match(r"https://github\.com/([\w.-]+)/([\w.-]+)", text)
    if match:
        return f"https://github.com/{match[1]}/{match[2].removesuffix('.git')}.git"
    if why := remote_problem(text):
        raise MigratorError(f"The repository address {why}.")
    return text


def _find(files: list[str], wanted: str) -> str | None:
    """The repository file whose path shares the longest ending with the link."""
    tail = [p.casefold() for p in PurePosixPath(wanted).parts]
    scores: dict[str, int] = {}
    for path in files:
        parts = [p.casefold() for p in PurePosixPath(path).parts]
        score = 0
        while score < min(len(parts), len(tail)) and parts[-1 - score] == tail[-1 - score]:
            score += 1
        if score:
            scores[path] = score
    best = [p for p, s in scores.items() if s == max(scores.values())] if scores else []
    return best[0] if len(best) == 1 else None


def connect(cfg: Config, link: str, repository: str = "") -> Config:
    """Return finished settings, or explain what is missing.

    Reads the repository and asks GitHub whether uploads are allowed. Nothing
    is written to the repository.
    """
    parts = read_link(link)
    address = repository or parts.repository
    if not address:
        raise NeedRepository("Enter the GitHub repository this image is in as well.")
    out = copy.deepcopy(cfg)
    repo, urls = out.repository, out.urls
    repo.remote, repo.local_clone = repository_address(address), None
    if repo.work_branch == type(repo)().work_branch:
        # A branch per computer, so people sharing a repository do not collide.
        repo.work_branch = f"asset-migrator/{secrets.token_hex(3)}"
    git = GitRepo(repo, out.workspace)
    try:
        repo.base_branch = git.default_branch(repo.remote)
    except GitError as exc:
        if parts.style == "pages" and not repository:
            raise NeedRepository("The repository could not be guessed from this link. Enter it below.") from None
        raise MigratorError("The repository could not be opened. Check the address, and that you can open it on "
                            f"GitHub.\n\n{exc}") from None
    git.prepare()
    git.refresh()
    files = list(git.tree(git.base_commit()).files)
    path = _find(files, parts.rest)
    if not path:
        raise MigratorError(f"This image was not found on the {repo.base_branch} branch of {address}. "
                            "Paste a link to an image that is in the repository.")
    folder = str(PurePosixPath(path).parent)
    repo.assets_dir = "images" if folder == "." else folder
    if parts.style in ("raw", "page"):
        urls.mode, urls.raw_repository, urls.raw_ref = "raw_github", parts.repository, "commit"
    else:
        base = link.strip().split("?")[0].split("#")[0].rsplit("/", 1)[0]
        urls.mode, urls.public_base, urls.public_base_maps_to = "public_base", base, "assets_dir"
        if folder == ".":
            urls.public_base_maps_to = "repo_root"
    if not git.may_push():
        raise MigratorError("The repository opened, but GitHub did not let you upload to it. Sign in with an "
                            "account that has write access, then try again.")
    repo.push_enabled = True
    out.require(need_naming=False)
    return out
