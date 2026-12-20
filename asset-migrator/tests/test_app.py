"""The screens, driven through Streamlit's test runner."""

import time
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from asset_migrator.config import load_config, save_config
from conftest import JOB, MJ, MJ2, git, image

APP = str(Path(__file__).parent.parent / "app.py")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSET_MIGRATOR_CONFIG", str(tmp_path / "config.yaml"))
    return lambda: AppTest.from_file(APP, default_timeout=60).run()


@pytest.fixture
def ready(cfg, tmp_path, app):
    """The app after setup, with a book dropped and an image folder given."""
    cfg.naming.strategy = None
    cfg.urls.relative_to = "site_root"
    save_config(cfg, tmp_path / "config.yaml")
    folder = tmp_path / "images"
    folder.mkdir()

    def start(book: str, file: str = "home.md", **images: bytes):
        for name, data in images.items():
            (folder / f"{name}.png").write_bytes(data)
        at = app()
        next(u for u in at.get("file_uploader") if "Markdown" in u.label).set_value(
            (file, book.encode(), "text/plain"))
        next(t for t in at.text_input if "folder" in t.label).set_value(str(folder))
        return at.run()

    return start


def settle(at):
    deadline = time.time() + 60
    while "job" in at.session_state and at.session_state["job"]:
        assert time.time() < deadline, "the background job did not finish"
        time.sleep(0.2)
        at.run()
    assert not at.exception, at.exception
    return at


def press(at, label):
    next(b for b in at.button if b.label == label).click()
    return settle(at.run())


def upload(at):
    """Confirm the check, then upload."""
    go = next(b for b in at.button if b.label.endswith("pdate my book"))
    assert go.disabled, "nothing may start before the user confirms"
    next(c for c in at.checkbox if c.label.startswith("I checked")).check()
    at.run()
    return press(at, go.label)


def labels(at):
    return [b.label for b in at.button]


def updated_book(tmp_path) -> str:
    return next((tmp_path / "workspace/output").glob("*/home.md")).read_text()


def test_first_start_only_asks_to_sign_in(app, repos, tmp_path):
    git(tmp_path, "config", "--global", f"url.{repos[0].as_uri()}.insteadOf",
        "https://github.com/fabfictionrpg/paging.git")
    at = app()
    assert at.title[0].value == "Sign in to GitHub" and not at.text_input
    at = press(at, "Sign in")
    assert at.title[0].value == "Asset Migrator" and at.success
    project = at.selectbox(key="project")
    assert project.value is None and project.options == ["+ New project", "assets/img"]
    assert at.radio(key="naming_style").value is None  # the user has to choose
    project.select_index(0)
    at.run()
    at.text_input(key="new_project").set_value("ASSETS/img")
    assert not at.run().exception
    assert next(b for b in at.button if b.label == "Check my book").disabled


def test_alt_text(ready, tmp_path, repos):
    at = ready(f"![Castle gate]({MJ})", castle_gate=image())
    (tmp_path / "images/castle_gate.png").rename(tmp_path / "images/Castle gate.png")
    at.radio(key="naming_style").set_value("alt_text")
    at = press(at.run(), "Check my book")
    at = upload(at)
    assert at.title[0].value == "Your updated book" and at.success
    assert updated_book(tmp_path) == "![Castle gate](/assets/img/castle-gate.png)"
    assert "castle-gate.png" in git(repos[0], "ls-tree", "-r", "--name-only", "asset-migrator/migration")
    assert load_config(tmp_path / "config.yaml").naming.strategy == "alt_text"


def test_name_list_with_an_unknown_link(ready, tmp_path):
    at = ready(f"![]({MJ})\n![]({MJ2})", castle=image(), tower=image("green"), gate=image("pink"))
    at.radio(key="naming_style").set_value("name_list")
    at.run()
    at.text_area(key="list_links").set_value(f"{MJ}\nhttps://cdn.midjourney.com/wrong.png")
    at.text_area(key="list_names").set_value("castle")
    at.run()
    assert any("2 links and 1 names" in w.value for w in at.warning)
    at.text_area(key="list_names").set_value("castle\ntower")
    at = press(at.run(), "Check my book")
    pick = at.selectbox(key=f"pick_{MJ2}")
    assert pick.options == ["tower"] and pick.value is None
    assert any("Names left" in m.value and "tower" in m.value for m in at.markdown)
    pick.set_value("tower")
    next(b for b in at.button if b.label == "Continue").click()
    at = settle(at.run())
    assert "Upload 2 images and update my book" in labels(at)
    upload(at)
    assert updated_book(tmp_path) == "![](/assets/img/castle.png)\n![](/assets/img/tower.png)"


def test_link_left_without_a_name_stays(ready, tmp_path):
    at = ready(f"![]({MJ})\n![]({MJ2})", castle=image())
    at.radio(key="naming_style").set_value("name_list")
    at.run()
    at.text_area(key="list_links").set_value(MJ)
    at.text_area(key="list_names").set_value("castle")
    at = press(at.run(), "Check my book")
    at = press(at, "Continue")
    at = upload(at)
    assert at.warning and updated_book(tmp_path) == f"![](/assets/img/castle.png)\n![]({MJ2})"
    at = press(at, "Continue")  # carry on later with the same book
    assert any("Continuing" in i.value for i in at.info)
    assert at.radio(key="naming_style").value == "name_list"


def test_uncertain_file_is_chosen_by_hand(ready, tmp_path):
    at = ready(f"![Gate]({MJ})", **{f"me_{JOB}_1": image()})
    at.radio(key="naming_style").set_value("alt_text")
    at = press(at.run(), "Check my book")
    pick = next(s for s in at.selectbox if s.label == "File for image 1")
    assert "likely" in pick.options[1]
    pick.select_index(1)
    at = press(at.run(), "Apply changes")
    at = upload(at)
    assert updated_book(tmp_path) == "![Gate](/assets/img/gate.png)"


def test_app_opens_images_and_picks_up_saved_files(ready, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    at = ready(f"![Castle gate]({MJ})\n![Old tower]({MJ2})")
    at.radio(key="naming_style").set_value("alt_text")
    at = press(at.run(), "Check my book")
    at.text_input(key="save_folder").set_value(str(downloads))
    at = press(at.run(), "Open the first image")
    assert opened == [MJ]
    for n, url in enumerate((MJ, MJ2)):
        name = url.rsplit("/", 1)[1].rsplit(".", 1)[0]
        (downloads / f"{name} ({n + 5}).png").write_bytes(image(("green", "pink")[n]))
        for _ in range(3):
            at.run()
    assert opened == [MJ, MJ2]
    at = settle(at)
    upload(at)
    assert updated_book(tmp_path) == ("![Castle gate](/assets/img/castle-gate.png)\n"
                                      "![Old tower](/assets/img/old-tower.png)")


def test_wrong_image_is_replaced_before_anything_is_uploaded(ready, tmp_path, repos):
    before = git(repos[0], "for-each-ref")
    at = ready(f"<h1>Keep</h1>\n\nThe old gate.\n\n<img src='{MJ}' alt='Castle'>\n\nIt creaks.", "home.html", Castle=image(), right=image("green"))
    at.radio(key="naming_style").set_value("alt_text")
    at = press(at.run(), "Check my book")
    shown = " ".join(t.value for t in at.text)
    assert "castle.png" in shown and "line 5, under: Keep" in shown
    assert "The old gate. [ THIS IMAGE ] It creaks." in shown
    at = press(at, "Wrong image")
    assert not any(c.label.startswith("I checked") and not c.disabled for c in at.checkbox)
    pick = next(s for s in at.selectbox if s.label == "File for image 1")
    pick.set_value("right.png")
    at = press(at.run(), "Apply changes")
    assert git(repos[0], "for-each-ref") == before
    upload(at)
    assert git(repos[0], "rev-parse", "asset-migrator/migration:assets/img/castle.png") == git(
        repos[0], "hash-object", str(tmp_path / "images/right.png"))


def test_book_is_shown_as_pages_with_the_chosen_images(ready, tmp_path, monkeypatch):
    shown, answer = [], {}

    def pages(**given):
        shown.append(given)
        return dict(answer) or None

    monkeypatch.setattr("streamlit.components.v1.declare_component", lambda *a, **k: pages)
    at = ready(f"# Keep\n\n![Castle]({MJ})\n\\page\n![Sea]({MJ2})", Castle=image())
    at.radio(key="naming_style").set_value("alt_text")
    press(at.run(), "Check my book")
    castle, sea = shown[-1]["images"]
    assert shown[-1]["renderer"] == "V3" and "midjourney" not in shown[-1]["text"]
    assert castle["name"] == "castle.png" and castle["ready"] and castle["src"].startswith("data:image/webp")
    assert sea["name"] == "Sea" and not sea["ready"] and sea["src"].startswith("data:image/svg")
    answer.update(action="wrong", key=castle["key"], at=1)
    settle(at.run())
    assert not shown[-1]["images"][0]["ready"], "the wrong image is taken out of the page"
    runs = len(shown)
    at.run()
    assert len(shown) == runs + 1 and not at.session_state["job"], "one press counts once"
