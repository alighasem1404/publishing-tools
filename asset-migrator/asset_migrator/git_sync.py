"""Git access through the git command line, without touching the user's checkout.

Commits are built in a throwaway worktree that contains only the files being
added. The user's working files, index and current branch are never modified.
There are no force pushes, resets or broad `git add` calls in this module.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterator
from urllib.parse import quote

from .config import RepositoryConfig, relative_path_problem, remote_problem
from .models import MigratorError
from .providers.local_files import IMAGE_EXTS

CREDENTIAL_RE = re.compile(r"(\w+://)[^/@\s]+@")


class GitError(MigratorError):
    pass


def find_git() -> str | None:
    """Git on the PATH, or in its usual Windows folders right after installing."""
    places = [os.environ.get(v, "") for v in ("ProgramFiles", "LOCALAPPDATA")]
    usual = [Path(places[0]) / "Git/cmd/git.exe", Path(places[1]) / "Programs/Git/cmd/git.exe"]
    return shutil.which("git") or next((str(p) for p in usual if p.is_file()), None)


def clean(text: str) -> str:
    """Remove credentials that Git may echo in messages."""
    return CREDENTIAL_RE.sub(r"\1", text).strip()


@dataclass
class Tree:
    """Files of one commit: path -> (mode, blob id)."""

    commit: str
    files: dict[str, tuple[str, str]] = field(default_factory=dict)

    def blob(self, path: str) -> str | None:
        return self.files[path][1] if path in self.files else None

    def in_folder(self, folder: str) -> dict[str, str]:
        prefix = folder + "/"
        return {p: blob for p, (_, blob) in self.files.items() if p.startswith(prefix)}


class GitRepo:
    def __init__(self, cfg: RepositoryConfig, workspace: str | Path):
        self.cfg = cfg
        self.workspace = Path(workspace)
        self.managed = not cfg.local_clone
        self.direct = cfg.branch_mode == "direct"
        self._hash: str | None = None
        if self.managed:
            key = hashlib.sha256((cfg.remote or "").encode()).hexdigest()[:16]
            self.path = self.workspace / "repos" / key
        else:
            self.path = Path(cfg.local_clone)

    # --- running git -------------------------------------------------------

    def git(self, *args: str, cwd: Path | None = None, check: bool = True, data: bytes | None = None,
            timeout: float = 300) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                            "GIT_COMMON_DIR", "GIT_PREFIX")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1", LC_ALL="C")
        command = [find_git() or "git", "-c", "core.longpaths=true", "-c", "core.autocrlf=false",
                   "-c", "core.quotepath=false", *args]
        source = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(command, cwd=cwd or self.path, env=env, capture_output=True,
                                    timeout=timeout, creationflags=flags, **source)
        except FileNotFoundError:
            raise GitError("Git is not installed, or the repository folder is missing.") from None
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} did not finish within {timeout:.0f} seconds.") from None
        if check and result.returncode:
            detail = clean(result.stderr.decode("utf-8", "replace"))[-1500:]
            raise GitError(f"git {args[0]} failed: {detail or 'no details given'}")
        return result

    def out(self, *args: str, **kwargs) -> str:
        return self.git(*args, **kwargs).stdout.decode("utf-8", "replace").strip()

    # --- repository facts --------------------------------------------------

    def prepare(self) -> None:
        """Make sure a repository is there. Clones only into the workspace."""
        if self.managed and not (self.path / ".git").exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(dir=self.path.parent, prefix="clone-"))
            try:
                self.git("clone", "--no-checkout", "--filter=blob:none", "-o", self.cfg.remote_name, "--",
                         self.cfg.remote, str(staging / "repo"), cwd=staging, timeout=1800)
                os.replace(staging / "repo", self.path)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        if self.git("rev-parse", "--git-dir", check=False).returncode:
            raise GitError(f"{self.path} is not a Git repository.")

    @property
    def remote_url(self) -> str | None:
        result = self.git("remote", "get-url", self.cfg.remote_name, check=False)
        return result.stdout.decode().strip() or None if result.returncode == 0 else None

    @property
    def lock_path(self) -> Path:
        common = Path(self.out("rev-parse", "--git-common-dir"))
        return (self.path / common).resolve() / "asset-migrator.lock"

    def target_id(self) -> str:
        """Identity of 'this repository and asset folder' for the manifest."""
        remote = self.remote_url
        if remote:
            name = re.sub(r"^\w+://(?:[^/@]+@)?|^[^/@\s]+@(?=[^/]+:)", "", remote)
            name = re.sub(r"(\.git)?/*$", "", name)
            name = re.sub(r"^([\w.-]+\.[\w-]+):(?!\\)", r"\1/", name).lower()
        else:
            name = str(self.path.resolve()).lower()
        return hashlib.sha256(f"{name}\0{self.cfg.assets_dir}".encode()).hexdigest()[:24]

    def _ref(self, ref: str) -> str | None:
        result = self.git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        return result.stdout.decode().strip() or None

    def _is_ancestor(self, old: str, new: str) -> bool:
        return self.git("merge-base", "--is-ancestor", old, new, check=False).returncode == 0

    def remote_heads(self) -> dict[str, str]:
        """Branches on the remote (read only)."""
        rows = self.out("ls-remote", "--heads", "--", self.cfg.remote_name, timeout=120).splitlines()
        pairs = (row.split("\t", 1) for row in rows if "\t" in row)
        return {ref.removeprefix("refs/heads/"): sha for sha, ref in pairs}

    def may_push(self) -> bool:
        """Ask the remote whether an upload would be accepted. Changes nothing."""
        name = self.cfg.work_branch if self.direct else f"{self.cfg.work_branch}-access-check"
        target = f"{self.base_commit()}:refs/heads/{name}"
        return self.git("push", "--dry-run", self.cfg.remote_name, target, check=False,
                        timeout=300).returncode == 0

    def refresh(self) -> None:
        """Fetch the base and migration branches, if there is a remote."""
        url = self.remote_url
        if not url:
            return
        if why := remote_problem(url):
            raise GitError(f"The repository's remote address {why}.")
        heads = self.remote_heads()
        if self.cfg.base_branch not in heads:
            raise GitError(f"The remote has no branch named {self.cfg.base_branch!r}.")
        tracking = f"refs/remotes/{self.cfg.remote_name}"
        wanted = [b for b in (self.cfg.base_branch, self.cfg.work_branch) if b in heads]
        self.git("fetch", "--no-tags", self.cfg.remote_name,
                 *(f"+refs/heads/{b}:{tracking}/{b}" for b in wanted), timeout=1800)
        stale = f"{tracking}/{self.cfg.work_branch}"
        if self.cfg.work_branch not in heads and self._ref(stale):
            self.git("update-ref", "-d", stale)  # same effect as fetch --prune

    def base_commit(self) -> str:
        name = self.cfg.base_branch
        sha = self._ref(f"refs/remotes/{self.cfg.remote_name}/{name}") or self._ref(f"refs/heads/{name}")
        if not sha:
            raise GitError(f"Base branch {name!r} was not found, or it has no commits yet.")
        return sha

    def start_commit(self) -> str:
        """Commit that the next migration commit builds on.

        Unmerged migration work is continued. Once it has been merged, the
        branch starts again from the base branch.
        """
        base, name = self.base_commit(), self.cfg.work_branch
        if self.direct:  # always on top of what GitHub has now
            return base
        local = self._ref(f"refs/heads/{name}")
        remote = self._ref(f"refs/remotes/{self.cfg.remote_name}/{name}")
        tip = local or remote
        if local and remote:
            if self._is_ancestor(local, remote):
                tip = remote
            elif not self._is_ancestor(remote, local):
                raise GitError(f"Your local and remote copies of {name!r} have diverged. "
                               "Reconcile them in Git, or choose another migration branch name.")
        return base if not tip or self._is_ancestor(tip, base) else tip

    def tree(self, commit: str) -> Tree:
        files = {}
        raw = self.git("ls-tree", "-r", "-z", "--full-tree", commit).stdout
        for entry in raw.split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                mode, _, blob = meta.decode().split()
                files[path.decode("utf-8", "surrogateescape")] = (mode, blob)
        return Tree(commit, files)

    def read_blob(self, blob: str) -> bytes:
        return self.git("cat-file", "blob", blob).stdout

    def blob_id(self, data: bytes) -> str:
        """The id Git gives this exact content (git hash-object --no-filters)."""
        if self._hash is None:
            result = self.git("rev-parse", "--show-object-format", check=False)
            self._hash = result.stdout.decode().strip() if result.returncode == 0 else "sha1"
        return hashlib.new(self._hash, b"blob %d\0" % len(data) + data).hexdigest()

    def check_free(self, tree: Tree, path: str) -> None:
        """Refuse paths that would pass through a file, link or submodule."""
        if why := relative_path_problem(path):
            raise GitError(f"{path!r} {why}.")
        parts = PurePosixPath(path).parts
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if parent in tree.files:
                raise GitError(f"{parent} is a file or link in the repository, not a folder.")

    def image_folders(self) -> list[str]:
        """Folders of the base branch that hold images, at any depth."""
        folders = {str(PurePosixPath(p).parent) for p in self.tree(self.base_commit()).files
                   if PurePosixPath(p).suffix.lower() in IMAGE_EXTS}
        return sorted(folders - {"."}, key=str.casefold)

    # --- writing -----------------------------------------------------------

    def _identity(self) -> list[str]:
        """A neutral author for computers where Git has no name set up."""
        if self.git("var", "GIT_AUTHOR_IDENT", check=False).returncode == 0 and self.git(
                "config", "user.email", check=False).returncode == 0:
            return []
        return ["-c", "user.name=Asset Migrator", "-c", "user.email=asset-migrator@localhost.invalid"]

    def _checked_out(self) -> bool:
        listing = self.out("worktree", "list", "--porcelain").splitlines()
        return f"branch refs/heads/{self.cfg.work_branch}" in listing

    @contextlib.contextmanager
    def _worktree(self, commit: str) -> Iterator[Path]:
        root = self.workspace / "worktrees"
        root.mkdir(parents=True, exist_ok=True)
        holder = Path(tempfile.mkdtemp(dir=root, prefix="w-"))
        path = holder / "tree"
        try:
            self.git("worktree", "add", "--detach", "--no-checkout", "--", str(path), commit)
            self.git("read-tree", "HEAD", cwd=path)  # index = commit, no files on disk
            yield path
        finally:
            self.git("worktree", "remove", "--force", str(path), check=False)
            shutil.rmtree(holder, ignore_errors=True)
            self.git("worktree", "prune", check=False)

    def commit_files(self, start: str, files: dict[str, bytes], message: str) -> str:
        """Commit exactly `files` on the migration branch and return the commit."""
        if not self.direct and self._checked_out():
            raise GitError(f"The branch {self.cfg.work_branch!r} is open in a working folder. Switch "
                           "that folder to another branch, then try again.")
        tree = self.tree(start)
        for path in files:
            self.check_free(tree, path)
        changed = {p: d for p, d in files.items() if tree.blob(p) != self.blob_id(d)}
        if not changed:
            return start
        branch = "refs/asset-migrator/last" if self.direct else f"refs/heads/{self.cfg.work_branch}"
        old = self._ref(branch)
        with self._worktree(start) as root:
            for path, data in changed.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            names = list(changed)
            for i in range(0, len(names), 50):  # stay below the Windows command length limit
                self.git("add", "--", *names[i:i + 50], cwd=root)
            staged = self.git("diff", "--cached", "--name-only", "-z", "HEAD", cwd=root).stdout
            staged_names = {n.decode("utf-8") for n in staged.split(b"\0") if n}
            if staged_names != set(changed):
                raise GitError("Git staged a different set of files than planned; nothing was committed.")
            self.git(*self._identity(), "commit", "--quiet", "-m", message, cwd=root)
            commit = self.out("rev-parse", "HEAD", cwd=root)
        self._check_commit(commit, start, changed)
        self.git("update-ref", branch, commit, old or "0" * len(commit))
        return commit

    def _check_commit(self, commit: str, start: str, files: dict[str, bytes]) -> None:
        names = self.git("diff-tree", "-r", "--no-commit-id", "--name-only", "-z", start, commit).stdout
        if {n.decode("utf-8") for n in names.split(b"\0") if n} != set(files):
            raise GitError("The commit contains unexpected files, so the branch was not updated.")
        tree = self.tree(commit)
        for path, data in files.items():
            if tree.blob(path) == self.blob_id(data):
                continue
            pointer = self.read_blob(tree.blob(path))[:200]
            if not pointer.startswith(b"version https://git-lfs.github.com/"):
                raise GitError(f"A repository rule changed the contents of {path} while committing. "
                               "Check .gitattributes; the branch was not updated.")

    def needs_push(self, commit: str) -> bool:
        """True when the remote has neither this commit nor its contents merged."""
        tracking = f"refs/remotes/{self.cfg.remote_name}"
        for name in (self.cfg.work_branch, self.cfg.base_branch):
            remote = self._ref(f"{tracking}/{name}")
            if remote and self._is_ancestor(commit, remote):
                return False
        return True

    def push(self, commit: str) -> None:
        url = self.remote_url
        if not url:
            raise GitError(f"The repository has no remote named {self.cfg.remote_name!r}.")
        if why := remote_problem(url):
            raise GitError(f"The repository's remote address {why}.")
        self.git("push", self.cfg.remote_name, f"{commit}:refs/heads/{self.cfg.work_branch}", timeout=1800)

    def compare_url(self) -> str | None:
        """GitHub page for opening a pull request, when the remote is GitHub."""
        if self.direct:
            return None
        match = re.search(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", self.remote_url or "")
        if not match:
            return None
        return (f"https://github.com/{match[1]}/{match[2]}/compare/"
                f"{quote(self.cfg.base_branch)}...{quote(self.cfg.work_branch)}?expand=1")

    def check_connection(self) -> dict:
        """Read-only test used by the settings screen."""
        self.prepare()
        remote = self.remote_url
        heads = self.remote_heads() if remote else {}
        base = self.cfg.base_branch
        found = base in heads if remote else bool(self._ref(f"refs/heads/{base}"))
        files = self.tree(self.base_commit()).in_folder(self.cfg.assets_dir) if found else {}
        return {"remote": clean(remote or ""), "base_branch_found": found,
                "work_branch_exists": self.cfg.work_branch in heads
                or bool(self._ref(f"refs/heads/{self.cfg.work_branch}")),
                "existing_assets": len(files)}
