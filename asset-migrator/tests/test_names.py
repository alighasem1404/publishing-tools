"""Name lists, matching by name, and setup from one link."""

from pathlib import Path

import pytest

from asset_migrator.config import Config, NamingConfig
from asset_migrator.connect import NeedRepository, connect, read_link, repository_address
from asset_migrator.git_sync import GitRepo
from asset_migrator.models import MigratorError
from asset_migrator.namelist import match_names, parse_name_list
from asset_migrator.pipeline import PlanOptions, make_documents
from asset_migrator.providers.local_files import from_bytes
from conftest import JOB, MJ, MJ2, git, image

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
    assert "castle-gate.png" in errors[MJ] and "no name" in errors[MJ2]


def test_names_in_other_scripts(engine):
    made = plan(engine, names={MJ: "قلعه قدیمی"}, local_files=[from_bytes("قلعه قدیمی.png", image())])
    assert next(iter(made.assets.values())).filename == "قلعه-قدیمی.png"


def test_alt_text_matches_files_by_name(engine):
    text = f"![Castle gate]({MJ}) ![x](https://cdn.midjourney.com/{JOB}/0_3.png)".encode()
    files = [from_bytes("Castle Gate.png", image())]
    made = engine().plan(make_documents([("a.md", text, "a.md")]),
                         PlanOptions(naming=NamingConfig(strategy="alt_text"), local_files=files))
    assert [a.filename for a in made.assets.values()] == ["castle-gate.png"]


# --- setup from a link ---

def test_reading_links():
    raw = read_link("https://raw.githubusercontent.com/me/site/refs/heads/main/img/My%20Pic.png")
    assert (raw.repository, raw.rest, raw.style) == ("me/site", "main/img/My Pic.png", "raw")
    assert read_link("https://github.com/me/site/blob/main/a/x.png?raw=true").repository == "me/site"
    assert read_link("https://me.github.io/site/img/x.png").repository == "me/site"
    assert read_link("https://example.com/img/x.png").repository is None
    for bad in ("x", "http://a.com/x.png", "https://raw.githubusercontent.com/me/s/main/x.png?token=ABC"):
        with pytest.raises(MigratorError):
            read_link(bad)
    assert repository_address("me/site") == "https://github.com/me/site.git"
    assert repository_address("https://github.com/me/site/tree/main/x") == "https://github.com/me/site.git"


def test_connect_fills_in_everything(repos, tmp_path):
    cfg = Config(workspace=str(tmp_path / "ws"))
    with pytest.raises(NeedRepository):
        connect(cfg, "https://example.com/img/existing.png")
    before = git(repos[0], "for-each-ref")
    out = connect(cfg, "https://example.com/img/existing.png", repos[0].as_uri())
    assert out.repository.assets_dir == "assets/img" and out.repository.base_branch == "main"
    assert out.urls.public_base == "https://example.com/img" and out.repository.push_enabled
    assert out.repository.work_branch != cfg.repository.work_branch
    assert git(repos[0], "for-each-ref") == before
    with pytest.raises(MigratorError, match="not found"):
        connect(cfg, "https://example.com/img/nothing.png", repos[0].as_uri())
    with pytest.raises(MigratorError, match="could not be opened"):
        connect(cfg, "https://example.com/x.png", (tmp_path / "no.git").as_uri())


def test_connect_raw_link(repos, tmp_path, monkeypatch):
    monkeypatch.setattr("asset_migrator.connect.repository_address", lambda text: repos[0].as_uri())
    out = connect(Config(workspace=str(tmp_path / "ws")),
                  "https://raw.githubusercontent.com/me/site/main/assets/img/existing.png")
    assert (out.urls.mode, out.urls.raw_repository, out.repository.assets_dir) == ("raw_github", "me/site", "assets/img")


def test_commit_works_without_a_git_identity(cfg, monkeypatch, tmp_path):
    (tmp_path / "empty").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty"))
    repo = GitRepo(cfg.repository, cfg.workspace)
    sha = repo.commit_files(repo.start_commit(), {"assets/img/n.png": image("pink")}, "m")
    assert git(cfg.repository.local_clone, "log", "-1", "--format=%an", sha) == "Asset Migrator"
