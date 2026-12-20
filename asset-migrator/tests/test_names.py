"""Name lists, matching by name, and the built-in repository."""

from pathlib import Path

import pytest

from asset_migrator.config import Config, NamingConfig
from asset_migrator.git_sync import GitError, GitRepo
from asset_migrator.models import MigratorError
from asset_migrator.namelist import match_names, parse_name_list
from asset_migrator.naming import tidy_name, validate_manual_name
from asset_migrator.pipeline import Migrator, PlanOptions, make_documents
from asset_migrator.preset import is_preset, preset_config
from asset_migrator.providers.local_files import from_bytes
from conftest import JOB, MJ, MJ2, git, image, served

HOSTS = ["cdn.midjourney.com"]
LIST = NamingConfig(strategy="name_list")
BOOK = f"![]({MJ})\n![]({MJ2})\n".encode()


def test_lines_are_paired_in_order():
    listed = parse_name_list(f"{MJ}\n{MJ2}\n", "Castle Gate\nOld Tower\n")
    assert listed.pairs == [(MJ, "Castle Gate"), (MJ2, "Old Tower")]
    spaced = parse_name_list(f"{MJ}\n\n{MJ2}", "a\nb")
    assert [n for _, n in spaced.pairs] == ["a", "b"]


def test_gaps_keep_their_place():
    listed = parse_name_list(f"{MJ}\n\n{MJ2}", "a\nb\n ")
    assert listed.pairs == [(MJ, "a")] and listed.spare_names == ["b"] and listed.bare_links == [MJ2]


def test_list_problems_are_explained():
    assert "2 links and 1 names" in parse_name_list(f"{MJ}\n{MJ2}", "a").problem
    assert "two different links" in parse_name_list(f"{MJ}\n{MJ2}", "Same\nsame").problem


def test_unmatched_links_and_left_over_names():
    other = f"https://cdn.midjourney.com/{JOB}/0_3.png"
    listed = parse_name_list(f"{MJ.replace('.png', '.webp?w=640')}\n{other}", "a\nb")
    match = match_names([MJ, MJ2], listed, HOSTS)
    assert match.names == {MJ: "a"}  # same job and variation in another size
    assert match.unnamed == [MJ2] and match.left_over == ["b"]


def plan(engine, **options):
    return engine().plan(make_documents([("home.md", BOOK, "home.md")]), PlanOptions(naming=LIST, **options))


def test_files_are_found_by_their_listed_name(engine):
    files = [from_bytes("castle-gate.png", image()), from_bytes("Old Tower.jpg", image("green", "JPEG")),
             from_bytes("tower.png", image("pink"))]
    made = plan(engine, names={MJ: "Castle Gate", MJ2: "Old Tower"}, local_files=files)
    assert [a.filename for a in made.assets.values()] == ["castle-gate.png", "old-tower.jpg"]
    result = engine().execute(made)
    assert Path(result.documents[0].output_path).read_text() == (
        "![](assets/img/castle-gate.png)\n![](assets/img/old-tower.jpg)\n")
    docs, options = engine().load_run(result.run_id)
    assert options.names == {MJ: "Castle Gate", MJ2: "Old Tower"}
    assert engine().execute(engine().plan(docs, options)).status == "complete"


def test_image_already_in_the_repository_needs_no_file(engine):
    made = plan(engine, names={MJ: "Existing"})
    assert made.ready[0].source_key == MJ and not next(iter(made.assets.values())).is_new
    result = engine().execute(made)
    assert result.status == "partial" and result.asset_commit is None
    assert Path(result.documents[0].output_path).read_text() == f"![](assets/img/existing.png)\n![]({MJ2})\n"


def test_correcting_a_wrong_name(engine, repos):
    clone = repos[1]
    (clone / "assets/img/tower.png").write_bytes(image("pink"))
    git(clone, "add", ".")
    git(clone, "commit", "-m", "tower")
    git(clone, "push", "origin", "main")
    engine().execute(plan(engine, names={MJ: "tower"}))
    fixed = plan(engine, names={MJ: "existing"})
    assert fixed.assets[fixed.items[0].group].filename == "existing.png"


def test_missing_name_and_missing_file_are_reported(engine):
    made = plan(engine, names={MJ: "Castle Gate"}, local_files=[from_bytes(f"x_{MJ2.split('/')[3]}_0_2.png", image())])
    errors = {i.source_key: i.error for i in made.unresolved}
    assert "castle-gate" in errors[MJ] and "no name" in errors[MJ2]


def test_names_in_other_scripts(engine):
    made = plan(engine, names={MJ: "قلعه قدیمی"}, local_files=[from_bytes("قلعه قدیمی.png", image())])
    assert next(iter(made.assets.values())).filename == "قلعه-قدیمی.png"


def test_alt_text_matches_files_by_name(engine):
    text = f"![Castle gate]({MJ}) ![x](https://cdn.midjourney.com/{JOB}/0_3.png)".encode()
    files = [from_bytes("Castle Gate.png", image())]
    made = engine().plan(make_documents([("a.md", text, "a.md")]),
                         PlanOptions(naming=NamingConfig(strategy="alt_text"), local_files=files))
    assert [a.filename for a in made.assets.values()] == ["castle-gate.png"]


# --- the built-in repository ---

def test_names_are_kept_as_written():
    keep = NamingConfig(strategy="name_list", keep_names=True)
    assert tidy_name("Amriel & Tarnak: Item.webp", keep) == "Amriel & Tarnak Item"
    assert tidy_name(" a/b\\c?  ", keep) == "a b c" and tidy_name("con", keep) == "con image"
    assert validate_manual_name("Castle Gate.png", "png", keep) == "Castle Gate.png"
    with pytest.raises(MigratorError):
        validate_manual_name("a/b", "png", keep)


@pytest.fixture
def direct(repos, tmp_path, web):
    """The preset, pointed at a practice repository."""
    cfg = preset_config(str(tmp_path / "ws"))
    cfg.repository.remote = repos[0].as_uri()
    cfg.repository.assets_dir = "Angels & Demons"
    cfg.urls.verify_wait_seconds = 0
    cfg.naming.strategy = "name_list"
    return cfg, lambda: Migrator(cfg, fetcher=web.fetcher(cfg.limits))


LINK = "https://github.com/fabfictionrpg/paging/blob/main/Angels%20%26%20Demons/Castle%20Gate.png?raw=true"


def test_preset_adds_to_main_with_the_owners_link(direct, repos, web):
    cfg, make = direct
    web.pages[LINK] = served(image())
    docs = make_documents([("home.md", f"![]({MJ})".encode(), None)])
    made = make().plan(docs, PlanOptions(names={MJ: "Castle Gate"}, local_files=[from_bytes("castle gate.png", image())]))
    # somebody else uploads between the check and the start
    (repos[1] / "other.txt").write_text("x")
    git(repos[1], "add", "."), git(repos[1], "commit", "-m", "other"), git(repos[1], "push", "origin", "main")
    result = make().execute(made)
    assert result.status == "complete", result.errors
    assert Path(result.documents[0].output_path).read_text() == f"![]({LINK})"
    names = git(repos[0], "ls-tree", "-r", "--name-only", "main").splitlines()
    assert {"Angels & Demons/Castle Gate.png", "assets/img/existing.png", "other.txt"} <= set(names)
    assert git(repos[0], "for-each-ref", "--format=%(refname)") == "refs/heads/main"


def test_upload_race_is_retried_and_never_replaces(direct, repos, web, monkeypatch):
    cfg, make = direct
    web.pages[LINK] = served(image())
    docs = make_documents([("home.md", f"![]({MJ})".encode(), None)])
    options = PlanOptions(names={MJ: "Castle Gate"}, local_files=[from_bytes("castle gate.png", image())])
    made, push, raced = make().plan(docs, options), GitRepo.push, []

    def racing(self, commit):
        if not raced:
            raced.append(1)
            (repos[1] / "late.txt").write_text("x")
            git(repos[1], "add", "."), git(repos[1], "commit", "-m", "late"), git(repos[1], "push", "origin", "main")
        push(self, commit)

    monkeypatch.setattr(GitRepo, "push", racing)
    assert make().execute(made).status == "complete"
    assert "late.txt" in git(repos[0], "ls-tree", "-r", "--name-only", "main")


def test_refused_upload_changes_nothing(direct, repos, monkeypatch):
    cfg, make = direct
    docs = make_documents([("home.md", f"![]({MJ})".encode(), None)])
    options = PlanOptions(names={MJ: "Castle Gate"}, local_files=[from_bytes("castle gate.png", image())])
    before = git(repos[0], "rev-parse", "main")

    def refuse(self, commit):
        raise GitError("no access")

    monkeypatch.setattr(GitRepo, "push", refuse)
    result = make().execute(make().plan(docs, options))
    assert result.errors and git(repos[0], "rev-parse", "main") == before
    assert Path(result.documents[0].output_path).read_text() == f"![]({MJ})"


def test_preset_is_valid_and_lists_projects(direct):
    cfg, _ = direct
    assert not cfg.problems() and is_preset(preset_config("x"))
    repo = GitRepo(cfg.repository, cfg.workspace)
    repo.prepare()
    assert repo.image_folders() == ["assets/img"]


def test_commit_works_without_a_git_identity(cfg, monkeypatch, tmp_path):
    (tmp_path / "empty").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty"))
    repo = GitRepo(cfg.repository, cfg.workspace)
    sha = repo.commit_files(repo.start_commit(), {"assets/img/n.png": image("pink")}, "m")
    assert git(cfg.repository.local_clone, "log", "-1", "--format=%an", sha) == "Asset Migrator"
