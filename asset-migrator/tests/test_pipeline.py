"""End-to-end behaviour against temporary repositories and a fake web."""

import json
from pathlib import Path

import pytest

from asset_migrator import cli
from asset_migrator.config import NamingConfig, save_config
from asset_migrator.git_sync import GitError, GitRepo
from asset_migrator.models import Cancelled, MigratorError, Status
from asset_migrator.naming import STRATEGIES
from asset_migrator.pipeline import PlanOptions, make_documents
from asset_migrator.providers.local_files import from_bytes
from asset_migrator.reporter import redact_url, zip_outputs
from conftest import JOB, JOB2, MJ, MJ2, git, image, served

BRANCH = "asset-migrator/migration"
HOME = f"# Home\n\n![Castle]({MJ})\n".encode()


def local(job=JOB, variant="0_1", color="red", fmt="PNG"):
    return from_bytes(f"me_{job}_{variant}.{fmt.lower()}", image(color, fmt))


def docs(*pairs):
    return make_documents([(*p, None)[:3] for p in pairs])


def run(engine, documents, **options):
    migrator = engine()
    return migrator.execute(migrator.plan(documents, PlanOptions(**options)))


def output(result, i=0) -> str:
    return Path(result.documents[i].output_path).read_bytes().decode()


def branch_files(clone):
    return set(git(clone, "ls-tree", "-r", "--name-only", BRANCH, "assets/img").splitlines())


@pytest.fixture
def public(cfg):
    cfg.urls.mode = "public_base"
    cfg.urls.public_base = "https://assets.example.com/img"
    cfg.urls.public_base_maps_to = "assets_dir"
    cfg.urls.verify_attempts = 2
    return cfg


# --- the main path ---

def test_markdown_end_to_end(engine, repos):
    result = run(engine, docs(("home.md", HOME)), local_files=[local()])
    assert result.status == "complete" and result.pushed
    assert output(result) == "# Home\n\n![Castle](../assets/img/home-001.png)\n"
    assert git(repos[0], "rev-parse", BRANCH) == result.asset_commit
    assert git(repos[1], "log", "-1", "--format=%s", BRANCH) == "chore(assets): migrate 1 external image"
    counts = result.report["counts"]
    assert (counts["links_replaced"], counts["images_added"], counts["sources_failed"]) == (1, 1, 0)
    assert json.loads((Path(result.output_dir) / "report.json").read_text("utf-8"))["status"] == "complete"
    assert b"PK" == zip_outputs(result.output_dir)[:2]


def test_dry_run_changes_nothing(engine, repos):
    def state():
        return [git(p, "for-each-ref") + git(p, "count-objects", "-v") for p in repos]

    before = state()
    plan = engine().plan(docs(("home.md", HOME)), PlanOptions(local_files=[local()]))
    assert plan.assets and state() == before
    assert list(plan.assets.values())[0].urls == {"d1": "../assets/img/home-001.png"}


def test_second_run_reuses_everything(engine, repos, cfg):
    first = run(engine, docs(("home.md", HOME)), local_files=[local()])
    cfg.naming = NamingConfig(strategy="content_hash")  # a new default must not rename old files
    second = run(engine, docs(("home.md", HOME)))  # and no files are needed this time
    assert second.status == "complete" and second.asset_commit is None
    assert output(second) == output(first)
    assert git(repos[1], "rev-parse", BRANCH) == first.asset_commit
    third = run(engine, docs(("home.md", output(first).encode(), "content/home.md")))
    assert third.status == "complete" and third.report["counts"]["link_occurrences"] == 0


def test_identical_bytes_share_one_file(engine, repos):
    text = f"![a]({MJ}) ![b]({MJ2})".encode()
    files = [local(), local(JOB2, "0_2")]
    result = run(engine, docs(("a.md", text, "a.md"), ("b.md", text, "b.md")), local_files=files)
    assert branch_files(repos[1]) == {"assets/img/existing.png", "assets/img/a-001.png"}
    assert result.report["counts"]["links_replaced"] == 4
    assert result.report["counts"]["unique_images"] == 1


def test_image_already_in_repository_is_reused(engine, repos):
    result = run(engine, docs(("home.md", HOME)), local_files=[local(color="blue")])
    assert result.asset_commit is None and "existing.png" in output(result)


def test_duplicates_can_be_kept_apart(engine, repos, cfg):
    cfg.naming.deduplicate_by_hash = False
    text = f"![a]({MJ}) ![b]({MJ2})".encode()
    run(engine, docs(("a.md", text, "a.md")), local_files=[local(), local(JOB2, "0_2")])
    assert {"assets/img/a-001.png", "assets/img/a-002.png"} <= branch_files(repos[1])
    again = run(engine, docs(("a.md", text, "a.md")))
    assert again.status == "complete" and again.asset_commit is None


def test_different_images_never_overwrite(engine, repos, cfg):
    cfg.naming.strategy = "alt_text"
    text = f"![Same]({MJ}) ![same]({MJ2}) ![existing](https://cdn.midjourney.com/{JOB}/0_3.png)".encode()
    files = [local(), local(JOB2, "0_2", "green"), local(JOB, "0_3", "pink")]
    result = run(engine, docs(("a.md", text, "a.md")), local_files=files)
    names = {Path(p).name for p in branch_files(repos[1])}
    assert len(names) == 4 and {"same.png", "existing.png"} <= names
    assert git(repos[1], "rev-parse", "main:assets/img/existing.png") == git(
        repos[1], "rev-parse", f"{BRANCH}:assets/img/existing.png")
    assert result.status == "complete"


@pytest.mark.parametrize("strategy", [s for s in STRATEGIES if s not in ("manual", "name_list")])
def test_every_strategy_runs_and_is_stable(engine, cfg, strategy):
    options = NamingConfig(strategy=strategy, prefix="hero", template="{date}-{alt}-{hash8}.{ext}")
    make = lambda: engine().plan(docs(("home.md", HOME)), PlanOptions(naming=options, local_files=[local()]))  # noqa: E731
    first, second = make(), make()
    assert [a.filename for a in first.assets.values()] == [a.filename for a in second.assets.values()]
    assert engine().execute(second).status == "complete"


def test_manual_names_and_edits(engine):
    options = NamingConfig(strategy="manual")
    plan = engine().plan(docs(("home.md", HOME)), PlanOptions(naming=options, local_files=[local()]))
    assert "Type a filename" in plan.unresolved[0].error
    result = run(engine, docs(("home.md", HOME)), naming=options, local_files=[local()], overrides={MJ: "cover.gif"})
    assert "cover.png" in output(result)
    bad = engine().plan(docs(("home.md", HOME)), PlanOptions(local_files=[local(color="pink")], overrides={MJ: "../x"},
                                                              matches={MJ: f"me_{JOB}_0_1.png"}))
    assert "folder path" in bad.unresolved[0].error


def test_numbers_do_not_shift_when_a_missing_image_arrives(engine, repos):
    text = f"![a]({MJ}) ![b]({MJ2})".encode()
    first = run(engine, docs(("a.md", text, "a.md")), local_files=[local(JOB2, "0_2", "green")])
    assert first.status == "partial" and "a-002.png" in output(first) and MJ in output(first)
    second = run(engine, docs(("a.md", text, "a.md")), local_files=[local()])
    assert output(second) == "![a](assets/img/a-001.png) ![b](assets/img/a-002.png)"


def test_extension_follows_real_format(engine):
    result = run(engine, docs(("home.md", HOME)), matches={MJ: "x.png"}, local_files=[from_bytes("x.png", image(fmt="WEBP"))])
    assert "home-001.webp" in output(result)


# --- failures leave links alone ---

@pytest.mark.parametrize("page,why", [
    (served(b"no", status=403), "refused"), (served(b"gone", status=404), "not at this address"),
    (served(b"<!doctype html><title>Just a moment", "text/html"), "web page"),
    (served(image(), "image/webp"), "labelled"), (served(image()[:50]), "damaged")])
def test_failed_source_keeps_its_link(engine, cfg, web, page, why):
    cfg.sources.direct_download_hosts = ["cdn.midjourney.com"]
    web.pages[MJ] = page
    web.pages[MJ2] = served(image("green"))
    text = f"![a]({MJ}) ![b]({MJ2})".encode()
    result = run(engine, docs(("a.md", text, "a.md")))
    assert result.status == "partial" and not result.documents[0].ready
    assert output(result) == f"![a]({MJ}) ![b](assets/img/a-002.png)"
    assert why in next(r["error"] for r in result.report["items"] if r["error"])


def test_downloads_are_off_by_default(engine, web):
    plan = engine().plan(docs(("home.md", HOME)))
    assert plan.unresolved and web.calls == []


def test_preview_does_not_ask_twice(engine, cfg, web):
    cfg.sources.direct_download_hosts = ["cdn.midjourney.com"]
    web.pages[MJ] = served(b"", status=403)
    options, migrator = PlanOptions(), engine()
    migrator.plan(docs(("home.md", HOME)), options)
    migrator.plan(docs(("home.md", HOME)), options)
    assert len(web.calls) == 1


def test_ambiguous_match_needs_a_choice(engine):
    files = [from_bytes(f"a_{JOB}_1.png", image()), from_bytes(f"b_{JOB}_2.png", image("green"))]
    plan = engine().plan(docs(("home.md", HOME)), PlanOptions(local_files=files))
    assert plan.unresolved[0].candidates == [f.file_id for f in files]
    chosen = engine().plan(docs(("home.md", HOME)), PlanOptions(local_files=files, matches={MJ: files[1].file_id}))
    assert chosen.ready


def test_bad_document_does_not_stop_others(engine):
    result = run(engine, docs(("bad.json", b"{oops"), ("home.md", HOME)), local_files=[local()])
    assert result.status == "partial" and len(result.documents) == 1
    assert "Invalid JSON" in result.report["document_errors"][0]["error"]


def test_relative_mode_needs_a_location(engine):
    with pytest.raises(MigratorError, match="where this file is"):
        engine().plan(docs(("other.md", HOME)))


# --- pushing, publishing and resuming ---

def test_failed_push_then_retry(engine, repos, monkeypatch):
    def refuse(self, commit):
        raise GitError("no network")

    with monkeypatch.context() as patch:
        patch.setattr(GitRepo, "push", refuse)
        first = run(engine, docs(("home.md", HOME)), local_files=[local()])
    assert first.status == "partial" and MJ in output(first) and not first.pushed
    assert first.report["items"][0]["status"] == Status.COMMITTED
    assert first.documents[0].candidate_path
    migrator = engine()
    second = migrator.execute(migrator.plan(*migrator.load_run(first.run_id)))
    assert second.status == "complete" and second.pushed and second.asset_commit is None
    assert git(repos[0], "rev-parse", BRANCH) == first.asset_commit


def test_public_link_waits_for_deployment(engine, public, web):
    url = "https://assets.example.com/img/home-001.png"
    first = run(engine, docs(("home.md", HOME)), local_files=[local()])
    assert first.status == "partial" and MJ in output(first)
    assert first.report["items"][0]["status"] == Status.PENDING
    assert url in Path(first.documents[0].candidate_path).read_text()
    assert web.calls.count(url) == 2
    web.pages[url] = served(image("green"))  # something else is there
    assert run(engine, docs(("home.md", HOME))).status == "partial"
    web.pages[url] = served(image())
    final = run(engine, docs(("home.md", HOME)))
    assert final.status == "complete" and url in output(final)


def test_rewritten_bytes_need_opt_in(engine, public, web):
    web.pages["https://assets.example.com/img/home-001.png"] = served(image(fmt="WEBP"), "image/webp")
    assert run(engine, docs(("home.md", HOME)), local_files=[local()]).status == "partial"
    public.urls.allow_rewritten_bytes = True
    result = run(engine, docs(("home.md", HOME)))
    assert result.status == "complete" and "not checked" in str(result.report["items"][0]["notes"])


def test_unpushed_public_assets_stay_pending(engine, public, web, repos):
    web.pages["https://assets.example.com/img/home-001.png"] = served(image())
    migrator = engine()
    result = migrator.execute(migrator.plan(docs(("home.md", HOME)), PlanOptions(local_files=[local()])), push=False)
    assert result.status == "partial" and not result.pushed and BRANCH not in git(repos[0], "branch")


def test_push_argument_cannot_exceed_settings(engine, cfg, repos):
    cfg.repository.push_enabled = False
    result = run(engine, docs(("home.md", HOME)), local_files=[local()])
    assert result.status == "complete" and not result.pushed and BRANCH not in git(repos[0], "branch")


def test_raw_github_links_are_pinned(engine, cfg, web):
    cfg.urls.mode, cfg.urls.raw_repository = "raw_github", "me/site"
    migrator = engine()
    plan = migrator.plan(docs(("home.md", HOME)), PlanOptions(local_files=[local()]))
    web.default = served(image())
    result = migrator.execute(plan)
    assert f"https://raw.githubusercontent.com/me/site/{result.asset_commit}/assets/img/home-001.png" in output(result)


def test_site_root_links(engine, cfg):
    cfg.urls.relative_to, cfg.urls.site_root_dir = "site_root", "assets"
    assert "(/img/other-001.png)" in output(run(engine, docs(("other.md", HOME)), local_files=[local()]))


def test_repository_change_after_preview(engine, repos):
    migrator = engine()
    plan = migrator.plan(docs(("home.md", HOME)), PlanOptions(local_files=[local()]))
    clone = repos[1]
    (clone / "assets/img/HOME-001.png").write_bytes(image("pink"))
    git(clone, "add", ".")
    git(clone, "commit", "-m", "other")
    git(clone, "push", "origin", "main")
    with pytest.raises(MigratorError, match="changed after the preview"):
        migrator.execute(plan)
    assert migrator.manifest.run(plan.run_id)["status"] == "failed"


def test_cancel_then_retry(engine, repos):
    stop = {"at": None}
    migrator = engine(progress=lambda s, d, t: stop.update(at=s), cancelled=lambda: stop["at"] == "Committing images")
    plan = migrator.plan(docs(("home.md", HOME)), PlanOptions(local_files=[local()]))
    with pytest.raises(Cancelled):
        migrator.execute(plan)
    fresh = engine()
    assert fresh.manifest.run(plan.run_id)["status"] == "cancelled"
    result = fresh.execute(fresh.plan(*fresh.load_run(plan.run_id)))
    assert result.status == "complete" and "home-001.png" in output(result)


# --- committing content ---

def test_content_commit_and_rerun_with_original(engine, cfg, repos):
    cfg.repository.commit_content = True
    first = run(engine, docs(("home.md", HOME.replace(b"\n", b"\r\n"))), local_files=[local()])
    assert first.status == "complete" and first.content_commit
    committed = git(repos[0], "show", f"{BRANCH}:content/home.md")
    assert committed == "# Home\n\n![Castle](../assets/img/home-001.png)"
    assert git(repos[0], "show", "--name-only", "--format=", first.content_commit) == "content/home.md"
    again = run(engine, docs(("home.md", HOME)))
    assert again.status == "complete" and again.content_commit is None


def test_content_that_differs_is_not_overwritten(engine, cfg, repos):
    cfg.repository.commit_content = True
    edited = HOME + b"local edit\n"
    result = run(engine, docs(("home.md", edited, "content/home.md")), local_files=[local()])
    assert result.status == "partial" and "differs" in result.documents[0].error
    assert "home-001" in output(result) and result.content_commit is None


# --- reports and command line ---

def test_reports_hide_signatures(engine):
    signed = MJ + "?w=2&X-Amz-Signature=abc&token=s3cret"
    result = run(engine, docs(("home.md", f"![a]({signed})".encode(), "content/home.md")), local_files=[local()])
    everything = b"".join(p.read_bytes() for p in Path(result.output_dir).glob("report.*")).decode()
    assert "s3cret" not in everything and "=abc" not in everything and "w=2" in everything
    assert redact_url("https://x.com/a?b=1") == "https://x.com/a?b=1"


def test_cli(cfg, repos, tmp_path, capsys):
    cfg.naming.strategy = None
    config, clone = tmp_path / "config.yaml", repos[1]
    save_config(cfg, config)
    (tmp_path / "images").mkdir()
    (tmp_path / f"images/{JOB}_0_1.png").write_bytes(image())
    page, common = str(clone / "content/home.md"), ["--config", str(config), "--json"]
    original = (clone / "content/home.md").read_bytes()

    def call(*args):
        code = cli.main([*args, *common])
        return code, json.loads(capsys.readouterr().out)

    assert call("scan", page)[1]["unique_sources"] == 1
    assert call("check")[0] == 1  # no naming style saved
    code, data = call("migrate", page, "--yes")
    assert code == 1 and "naming style" in data["error"]
    naming = ["--naming", "document_sequence"]
    assert call("migrate", page, *naming, "--dry-run")[0] == 2  # image still missing
    images = ["--images", str(tmp_path / "images")]
    assert call("migrate", page, *naming, *images, "--dry-run")[0] == 0
    assert BRANCH not in git(clone, "branch")
    code, data = call("migrate", page, *naming, *images, "--yes")
    assert code == 0 and data["status"] == "complete" and data["pushed"]
    assert call("retry", "--run-id", data["run_id"], "--yes")[0] == 0
    assert len(call("runs")[1]) == 2
    assert (clone / "content/home.md").read_bytes() == original


def test_cli_needs_approval(cfg, repos, tmp_path, capsys, monkeypatch):
    save_config(cfg, tmp_path / "c.yaml")
    monkeypatch.setattr("sys.stdin", open(tmp_path / "c.yaml"))
    code = cli.main(["migrate", str(repos[1] / "content/home.md"), "--config", str(tmp_path / "c.yaml")])
    assert code == 1 and "--yes" in capsys.readouterr().err
