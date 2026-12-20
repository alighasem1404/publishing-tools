import pytest

from asset_migrator.config import RepositoryConfig
from asset_migrator.git_sync import GitError, GitRepo, clean
from asset_migrator.manifest import exclusive_lock
from asset_migrator.models import MigratorError
from conftest import git, image

BRANCH = "asset-migrator/migration"


@pytest.fixture
def repo(cfg):
    return GitRepo(cfg.repository, cfg.workspace)


def commit(repo, files=None):
    repo.refresh()
    return repo.commit_files(repo.start_commit(), files or {"assets/img/new.png": image("green")}, "msg")


def test_commit_leaves_dirty_checkout_alone(repo, repos):
    clone = repos[1]
    (clone / "content/home.md").write_text("unsaved work")
    (clone / "untracked.txt").write_text("x")
    (clone / "staged.txt").write_text("x")
    git(clone, "add", "staged.txt")
    before = git(clone, "status", "--porcelain"), git(clone, "rev-parse", "HEAD")
    sha = commit(repo)
    assert (git(clone, "status", "--porcelain"), git(clone, "rev-parse", "HEAD")) == before
    assert git(clone, "branch", "--show-current") == "main"
    assert git(clone, "diff-tree", "-r", "--no-commit-id", "--name-only", sha) == "assets/img/new.png"
    assert git(clone, "rev-parse", BRANCH) == sha
    assert (clone / "content/home.md").read_text() == "unsaved work"
    assert len(git(clone, "worktree", "list").splitlines()) == 1


def test_push_only_touches_work_branch(repo, repos):
    remote = repos[0]
    main = git(remote, "rev-parse", "main")
    sha = commit(repo)
    assert repo.needs_push(sha)
    repo.push(sha)
    assert git(remote, "rev-parse", BRANCH) == sha and git(remote, "rev-parse", "main") == main
    assert not repo.needs_push(sha)


def test_branch_continues_then_restarts_after_merge(repo, repos):
    remote, clone = repos
    first = commit(repo)
    repo.push(first)
    second = commit(repo, {"assets/img/b.png": image("pink")})
    assert git(clone, "rev-parse", f"{second}^") == first
    repo.push(second)
    git(clone, "merge", "--no-ff", "-m", "merge", second)
    git(clone, "push", "origin", "main")
    repo.refresh()
    assert repo.start_commit() == git(clone, "rev-parse", "main")


def test_diverged_branch_is_refused(repo, repos):
    remote, clone = repos
    repo.push(commit(repo))
    tree = git(clone, "rev-parse", "main^{tree}")
    other = git(clone, "commit-tree", tree, "-p", "main", "-m", "other")
    git(clone, "update-ref", f"refs/heads/{BRANCH}", other)
    with pytest.raises(GitError, match="diverged"):
        repo.start_commit()


def test_checked_out_work_branch_is_refused(repo, repos):
    commit(repo)
    git(repos[1], "checkout", BRANCH)
    with pytest.raises(GitError, match="open in a working folder"):
        commit(repo, {"assets/img/z.png": image("pink")})


def test_unsafe_paths(repo):
    for path in ("../x.png", "/x.png", ".git/config", "a/.git/x", "content/home.md/x.png"):
        with pytest.raises(GitError):
            commit(repo, {path: b"x"})


def test_symlink_folder_is_refused(repo, repos):
    clone = repos[1]
    blob = GitRepo.git(repo, "hash-object", "-w", "--stdin", data=b"/tmp").stdout.decode().strip()
    git(clone, "update-index", "--add", "--cacheinfo", f"120000,{blob},linked")
    git(clone, "commit", "-m", "link")
    git(clone, "push", "origin", "main")
    with pytest.raises(GitError, match="file or link"):
        commit(repo, {"linked/x.png": image()})


def test_content_rules_that_alter_images_are_caught(repo, repos):
    clone = repos[1]
    (clone / ".gitattributes").write_text("*.png text eol=lf\n")
    git(clone, "add", ".gitattributes")
    git(clone, "commit", "-m", "attrs")
    git(clone, "push", "origin", "main")
    data = b"\x89PNG\r\n\x1a\nrest"
    with pytest.raises(GitError, match="gitattributes"):
        commit(repo, {"assets/img/new.png": data})
    assert repo._ref(f"refs/heads/{BRANCH}") is None


def test_managed_clone(repos, tmp_path):
    cfg = RepositoryConfig(remote=repos[0].as_uri(), base_branch="main", assets_dir="assets/img")
    repo = GitRepo(cfg, tmp_path / "ws")
    facts = repo.check_connection()
    assert facts["base_branch_found"] and facts["existing_assets"] == 1
    repo.push(commit(repo))
    assert BRANCH in git(repos[0], "branch")


def test_blob_id_matches_git(repo, repos):
    assert repo.blob_id(image("blue")) == git(repos[1], "rev-parse", "main:assets/img/existing.png")


def test_compare_url_and_credentials(repo, monkeypatch):
    for url in ("git@github.com:me/site.git", "https://github.com/me/site", "ssh://git@github.com/me/site.git"):
        monkeypatch.setattr(GitRepo, "remote_url", url)
        assert repo.compare_url() == f"https://github.com/me/site/compare/main...{BRANCH}?expand=1"
    assert clean("fatal: https://me:token@github.com/x") == "fatal: https://github.com/x"


def test_lock(tmp_path):
    with exclusive_lock(tmp_path / "l"):
        with pytest.raises(MigratorError, match="Another migration"):
            with exclusive_lock(tmp_path / "l"):
                pass
    with exclusive_lock(tmp_path / "l"):
        pass
