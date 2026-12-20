"""Asset Migrator's screens. The engine in asset_migrator does the work."""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import os
import subprocess
import sys
import threading
import traceback
import webbrowser
from dataclasses import dataclass, field, replace
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components
from PIL import Image

from asset_migrator.collector import Collector, Store, downloads_folder
from asset_migrator.config import Config, ConfigError, load_config, save_config
from asset_migrator.context import place_of
from asset_migrator.git_sync import GitRepo, find_git
from asset_migrator.homebrewery import VIEWER, Book, read_book
from asset_migrator.manifest import Manifest
from asset_migrator.models import Cancelled, Document, MigratorError, Plan, PlanItem
from asset_migrator.naming import tidy_name
from asset_migrator.namelist import match_names, parse_name_list
from asset_migrator.pipeline import Migrator, PlanOptions, make_documents
from asset_migrator.providers.local_files import from_bytes, load_path, load_zip
from asset_migrator.preset import REPOSITORY, is_preset, preset_config
from asset_migrator.reporter import item_rows, redact_url, zip_outputs
from asset_migrator.scanner import decode_document
from asset_migrator.url_resolver import UrlResolver

CONFIG_PATH = Path(os.environ.get("ASSET_MIGRATOR_CONFIG") or Path(__file__).parent / "config.yaml")
URL_MODES = {"public_base": "Full public address (GitHub Pages, CDN or your site)",
             "relative": "Relative path inside the same site or repository",
             "raw_github": "Raw GitHub address (public repositories only)"}
NAMING = {"alt_text": "Use each image's alt text", "name_list": "Use my list of links and names"}
STATUS_TEXT = {"replaced": "Done", "failed": "Needs attention", "pending_deployment": "Waiting for your site",
               "committed": "Saved, not uploaded", "pushed": "Uploaded, not confirmed", "planned": "New",
               "reused": "Already uploaded"}
SKIP = "\0skip"
PREVIEW_SIZE, PREVIEW_HEIGHT = 1000, 820
state = st.session_state


# --- background work -------------------------------------------------------

@dataclass
class Job:
    """A plan or migration running beside the page, so Stop keeps working."""

    kind: str
    stage: str = "Starting"
    done: int = 0
    total: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: str | None = None
    context: dict = field(default_factory=dict)

    def progress(self, stage: str, done: int, total: int) -> None:
        self.stage, self.done, self.total = stage, done, total


def start_job(kind: str, cfg: Config, work, **context) -> None:
    job = Job(kind, context=context)

    def run() -> None:
        try:
            job.result = work(Migrator(cfg, progress=job.progress, cancelled=job.stop.is_set))
        except Cancelled as exc:
            job.error = str(exc)
        except MigratorError as exc:
            job.error = str(exc)
        except Exception as exc:
            traceback.print_exc()
            job.error = f"Unexpected problem ({type(exc).__name__}). Details are in the terminal window."
        finally:
            job.finished.set()

    state.job = job
    threading.Thread(target=run, daemon=True).start()


@st.fragment(run_every=0.5)
def job_panel() -> None:
    job: Job = state.job
    if job.finished.is_set():
        st.rerun()
    st.subheader("Checking your book" if job.kind == "plan" else "Updating your book")
    st.progress(job.done / job.total if job.total else 0.0,
                text=f"{job.stage}{f': {job.done} of {job.total}' if job.total else ''}")
    if job.stop.is_set():
        st.caption("Stopping after the current step.")
    elif st.button("Stop"):
        job.stop.set()


def collect_job() -> None:
    """Move a finished job's outcome into the page state."""
    job: Job | None = state.get("job")
    if not job or not job.finished.is_set():
        return
    state.job, state.problem = None, job.error
    if job.kind == "plan":
        state.plan, state.plan_key = job.result, job.context["key"]
        state.version = state.get("version", 0) + 1
    else:
        state.plan, state.resume = None, None
        state.run_id = job.context["run_id"]
        state.view = "result"


# --- shared pieces ---------------------------------------------------------

def current_config() -> Config:
    if CONFIG_PATH.exists():
        return load_config(CONFIG_PATH)
    return preset_config(str(CONFIG_PATH.resolve().parent / "workspace"))


def go(view: str) -> None:
    state.view = view
    st.rerun()


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def option_index(options: list, value) -> int | None:
    return options.index(value) if value in options else None


@st.cache_data(max_entries=2000, show_spinner=False)
def thumbnail(workspace: str, sha256: str) -> str | None:
    """Small data URI made from the cached, already validated image."""
    data = Manifest(workspace).image_bytes(sha256)
    if not data:
        return None
    with Image.open(io.BytesIO(data)) as image:
        small = image.convert("RGBA")
        small.thumbnail((96, 96))
        buffer = io.BytesIO()
        small.save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


@st.cache_data(max_entries=1000, show_spinner=False)
def large_preview(workspace: str, sha256: str) -> bytes | None:
    data = Manifest(workspace).image_bytes(sha256)
    if not data:
        return None
    with Image.open(io.BytesIO(data)) as image:
        small = image.convert("RGBA")
        small.thumbnail((PREVIEW_SIZE, PREVIEW_SIZE))
        buffer = io.BytesIO()
        small.save(buffer, "WEBP", quality=85)
    return buffer.getvalue()


# --- first start ------------------------------------------------------------

def git_screen() -> None:
    st.title("One thing to install")
    st.write("Asset Migrator uses Git, a free program, to upload images to GitHub.")
    if sys.platform == "win32" and st.button("Install Git", type="primary"):
        with st.spinner("Installing. Windows may ask for permission."):
            try:
                subprocess.run(["winget", "install", "--id", "Git.Git", "-e", "--source", "winget",
                                "--accept-source-agreements", "--accept-package-agreements"],
                               capture_output=True, timeout=1200)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if find_git():
            st.rerun()
        st.error("Git could not be installed automatically. Download it below, then come back.")
    if st.button("Open the Git download page"):
        webbrowser.open("https://git-scm.com/downloads")
    if st.button("I have installed it"):
        st.rerun()


def setup_screen() -> None:
    """Sign in to GitHub. The repository itself is built in (preset.py)."""
    cfg = current_config()
    first = not CONFIG_PATH.exists()
    custom = not is_preset(cfg)
    st.title("Sign in to GitHub" if first else "Settings")
    if not custom:
        st.write(f"Your images go to **{REPOSITORY}**. Sign in with a GitHub account that can add files there.")
    if st.button("Sign in" if first else "Sign in again", type="primary"):
        state.setup_error = None
        try:
            with st.spinner("Connecting. GitHub may open a sign-in window. The first time can take a minute."):
                git = GitRepo(cfg.repository, cfg.workspace)
                git.prepare()
                git.refresh()
                if not git.may_push():
                    raise MigratorError("GitHub did not accept this sign-in, or the account may not add files to "
                                        "this repository. Ask the owner for access, then try again.")
        except MigratorError as exc:
            state.setup_error = str(exc)
        else:
            if first:
                save_config(cfg, CONFIG_PATH)
            state.notice, state.folders = "You are signed in.", None
            go("main")
    if not first and st.button("Back"):
        go("main")
    if state.get("setup_error"):
        st.warning(state.setup_error)
    if custom:
        with st.expander("Set everything up by hand"):
            advanced_settings()


# --- main screen --------------------------------------------------------------

def main_screen() -> None:
    cfg = current_config()
    title, history, settings = st.columns([6, 1.2, 1.2], vertical_alignment="center")
    title.title("Asset Migrator")
    if history.button("History", width="stretch"):
        go("result")
    if settings.button("Settings", width="stretch"):
        go("setup")
    if notice := state.pop("notice", None):
        st.success(notice)
    if state.get("problem"):
        st.error(state.problem)

    resume = state.get("resume")
    if resume:
        st.info("Continuing: " + ", ".join(d.name for d in resume["documents"]))
        if st.button("Start with another book"):
            state.resume, state.plan = None, None
            st.rerun()
        documents = resume["documents"]
    else:
        documents = book_input(cfg)
    cfg.repository.assets_dir = project_input(cfg, resume)
    local_files = images_input(cfg)
    naming, listed = naming_input(cfg, resume)

    if state.get("job"):  # the inputs stay above, so they keep their files
        job_panel()
        return
    ready = bool(documents) and bool(cfg.repository.assets_dir) and naming.strategy is not None and (listed is None or not listed.problem)
    list_key = repr(listed)
    if state.get("list_key") != list_key:
        state.list_key, state.picked, state.unnamed_ok = list_key, {}, False
    key = hashlib.sha256(repr((
        [(d.name, d.repo_path, hashlib.sha256(d.data).hexdigest()) for d in documents],
        [(f.file_id, f.size) for f in local_files], naming, cfg, list_key)).encode()).hexdigest()

    def check() -> None:
        """Pair names first, and ask about links the list does not cover."""
        names: dict[str, str] = {}
        if naming.strategy == "name_list":
            if resume and listed is None:
                names = resume["options"].names
            else:
                found = Migrator(cfg).scan(documents)
                keys = list(dict.fromkeys(o.source_key for o in found.occurrences))
                match = match_names(keys, listed, cfg.sources.allowed_hosts)
                picked = {k: v for k, v in state.picked.items() if k in match.unnamed}
                missing = [k for k in match.unnamed if k not in picked]
                if missing and not state.unnamed_ok:
                    names_dialog(match.unnamed, match.left_over)
                    return
                names = match.names | picked
        saved, store = {}, Store(cfg.workspace)
        for k in {o.source_key for o in Migrator(cfg).scan(documents).occurrences}:
            if k not in state.matches and k not in state.skip and (file := store.get(k)):
                saved[k] = file
        options = PlanOptions(naming, [*local_files, *saved.values()],
                              state.matches | {k: f.file_id for k, f in saved.items()},
                              set(state.skip), wrong=set(state.wrong), overrides=dict(state.overrides), names=names)
        docs = copy.deepcopy(documents)
        state.problem = None
        start_job("plan", cfg, lambda engine: engine.plan(docs, options), key=key)
        st.rerun()

    if st.button("Check my book", type="primary" if not state.get("plan") else "secondary", disabled=not ready):
        state.collector = None
        state.unnamed_ok = False  # ask again about links that were left without a name
        check()
    elif state.pop("recheck", False):
        check()
    plan: Plan | None = state.get("plan")
    if plan and state.plan_key != key:
        st.info("You changed something above. Check the book again.")
    elif plan:
        review(plan, cfg, naming, local_files)


def book_input(cfg: Config) -> list[Document]:
    st.subheader("1. Your book")
    uploads = st.file_uploader("Drop your Markdown, JSON or HTML file", accept_multiple_files=True,
                               type=["md", "markdown", "json", "html", "htm"], key="content_files")
    rows = [(u.name, u.getvalue(), None) for u in uploads]
    if rows and (cfg.repository.commit_content or (
            cfg.urls.mode == "relative" and cfg.urls.relative_to == "content_file")):
        with st.expander("Where these files are in the repository"):
            st.caption("Leave empty to find each file automatically by its exact contents.")
            rows = [(name, data, st.text_input(name, key=f"path_{i}_{name}", placeholder=f"content/{name}").strip())
                    for i, (name, data, _) in enumerate(rows)]
    return make_documents(rows)


NEW_PROJECT = "\0new"


def project_input(cfg: Config, resume: dict | None) -> str | None:
    """Folder of this book's project in the image repository."""
    st.subheader("2. Project")
    if resume and resume["project"]:
        st.write(resume["project"])
        return resume["project"]
    if state.get("folders") is None:
        repo = GitRepo(cfg.repository, cfg.workspace)
        try:
            with st.spinner("Getting your projects from GitHub"):
                repo.prepare()
                if repo.managed:
                    repo.refresh()
                state.folders = repo.image_folders()
        except MigratorError as exc:
            st.error(f"Your projects could not be loaded. Check your internet connection.\n\n{exc}")
            st.button("Try again")
            return None
    options = [NEW_PROJECT, *state.folders]
    chosen = st.selectbox("Which project is this book for?", options, key="project",
                          index=option_index(options, cfg.repository.assets_dir), placeholder="Choose a project",
                          format_func=lambda v: "+ New project" if v == NEW_PROJECT else v)
    if chosen != NEW_PROJECT:
        return chosen
    typed = st.text_input("Name of the new project", key="new_project")
    name = tidy_name(typed, cfg.naming)
    if not name:
        return None
    existing = next((f for f in state.folders if f.casefold() == name.casefold()), None)
    if existing:
        st.caption(f"{existing} already exists, so its folder is used.")
    elif name != typed.strip():
        st.caption(f"The folder will be called {name}.")
    return existing or name


def images_input(cfg: Config) -> list:
    st.subheader("3. Your images")
    uploads = st.file_uploader("Drop the images, or one ZIP file", accept_multiple_files=True,
                               type=["png", "jpg", "jpeg", "webp", "gif", "zip"], key="image_files")
    folder = st.text_input("Or paste a folder on this computer", key="image_path",
                           placeholder=r"C:\Users\you\Pictures\book-images").strip().strip('"')
    st.caption("No files yet? Skip this. The app opens each image for you in step 5.")
    files: list = []
    try:
        for upload in uploads:
            data = upload.getvalue()
            files += load_zip(data, upload.name, cfg.limits) if upload.name.lower().endswith(".zip") else [
                from_bytes(upload.name, data)]
        if folder:
            files += load_path(folder, cfg.limits)
    except MigratorError as exc:
        st.error(str(exc))
        return []
    unique: dict[str, object] = {}
    for file in files:
        base, n = file.file_id, 1
        while file.file_id in unique:
            n += 1
            file.file_id = f"{base} ({n})"
        unique[file.file_id] = file
    if files:
        st.caption(f"{plural(len(files), 'image')} found.")
    return list(unique.values())


def naming_input(cfg: Config, resume: dict | None):
    """The two naming choices. Nothing is chosen until the user has picked once."""
    st.subheader("4. Image names")
    saved = resume["options"].naming if resume else cfg.naming
    keys = list(NAMING)
    strategy = st.radio("How should the images be named?", keys, format_func=NAMING.get, key="naming_style",
                        index=option_index(keys, saved.strategy), label_visibility="collapsed")
    naming = replace(saved, strategy=strategy)
    if strategy == "alt_text":
        example = "Castle at night.png" if naming.keep_names else "castle-at-night.png"
        st.caption(f"Example: alt text \"Castle at night\" becomes {example}. "
                   "Images without alt text are numbered.")
    if strategy != "name_list":
        return naming, None
    if resume and resume["options"].names and not st.checkbox("Change the name list"):
        return naming, None
    left, right = st.columns(2)
    links = left.text_area("Links, one per line", key="list_links", height=220)
    names = right.text_area("Names, one per line", key="list_names", height=220)
    listed = parse_name_list(links, names)
    if not listed.pairs and not listed.problem:
        listed.problem = "Paste your links and names. The first name belongs to the first link, and so on."
        st.caption(listed.problem)
    elif listed.problem:
        st.warning(listed.problem)
    else:
        link, name = listed.pairs[0]
        st.caption(f"{plural(len(listed.pairs), 'pair')}. First: {name} is {redact_url(link)[-48:]}")
    return naming, listed


@st.dialog("Some links have no name", width="large")
def names_dialog(unnamed: list[str], left_over: list[str]) -> None:
    """Let the user look at each link and pick one of the names still free."""
    count = plural(len(unnamed), "link")
    st.write(f"{count} in your book {'is' if len(unnamed) == 1 else 'are'} not in your list. "
             "Open each one in your browser, then pick its name.")
    chosen = {k: state.get(f"pick_{k}") or state.picked.get(k) for k in unnamed}
    for n, key in enumerate(unnamed, 1):
        others = {(v or "").casefold() for k, v in chosen.items() if k != key}
        options = [name for name in left_over if name.casefold() not in others]
        mine = chosen[key]
        if mine and mine not in options:
            options.append(mine)
        show, pick = st.columns([3, 2], vertical_alignment="bottom")
        show.code(redact_url(key), language=None, wrap_lines=True)
        if show.button("Open image", key=f"open_{n}"):
            webbrowser.open(key)
        chosen[key] = pick.selectbox(
            f"Name for link {n}", options, index=option_index(options, mine), key=f"pick_{key}",
            placeholder="Pick a name" if options else "Type a name",
            accept_new_options=not left_over)  # typing only when the list has no names to pick
    taken = {(v or "").casefold() for v in chosen.values()}
    free = [name for name in left_over if name.casefold() not in taken]
    st.markdown("**Names left:** " + (", ".join(f"`{n.replace('`', '')}`" for n in free) if free else "none"))
    given = [v.casefold() for v in chosen.values() if v]
    twice = len(given) != len(set(given))
    if twice:
        st.warning("Two links have the same name. Give each link its own name.")
    open_links = sum(not v for v in chosen.values())
    if open_links:
        st.caption(f"{plural(open_links, 'link')} without a name will stay unchanged in your book.")
    if st.button("Continue", type="primary", disabled=twice):
        state.picked = {k: v for k, v in chosen.items() if v}
        state.unnamed_ok, state.recheck = True, True
        st.rerun()


# --- review and start -----------------------------------------------------------

def review(plan: Plan, cfg: Config, naming, local_files: list) -> None:
    st.subheader("5. Check the images")
    names = {d.doc_id: d.name for d in plan.documents}
    for doc_id, why in plan.scan.errors.items():
        st.error(f"{names[doc_id]}: {why}")
    for warning in plan.warnings:
        st.caption(warning)
    if not plan.items:
        st.info(f"No image links from {', '.join(cfg.sources.allowed_hosts)} were found. "
                "Add other hosts in Settings if your book uses them.")
        return
    new = sum(a.is_new for a in plan.assets.values())
    ready, waiting = len(plan.ready), len(plan.unresolved)
    st.write(f"**{plural(ready, 'image')} ready**" + (f", **{waiting} still need attention**" if waiting else ""))
    collect_images(plan, cfg)
    if state.get("collector"):
        return
    choices, pending = file_choices(plan, cfg, local_files)
    if state.wrong and st.button("Undo: use the images I marked as wrong"):
        state.wrong, state.recheck = set(), True
        st.rerun()
    image_cards(plan, cfg, book_preview(plan, cfg))
    table = [{
        "Image": thumbnail(cfg.workspace, item.image.sha256) if item.image else None,
        "Name": row["filename"] or "", "Status": STATUS_TEXT.get(item.status, item.status),
        "Note": row["error"] or "; ".join(row["notes"]), "Old link": row["source_url"],
    } for item, row in zip(plan.items, item_rows(plan))]
    with st.expander("Change names, or see the whole list"):
        edited = st.data_editor(
            table, hide_index=True, width="stretch", key=f"table_{state.version}",
            disabled=["Image", "Status", "Note", "Old link"],
            column_config={"Image": st.column_config.ImageColumn(width="small"),
                           "Name": st.column_config.TextColumn(help="Click a name to change it.")})
    changes = {}
    for item, before, after in zip(plan.items, table, edited):
        typed = (after["Name"] or "").strip()
        if typed != before["Name"] and item.image and not (item.group and not plan.assets[item.group].is_new):
            changes[item.source_key] = typed
    if changes or pending:
        if st.button("Apply changes", type="primary"):
            for key, typed in changes.items():
                state.overrides.pop(key, None)
                if typed:
                    state.overrides[key] = typed
            state.matches = {k: v for k, v in choices.items() if v != SKIP}
            state.skip = {k for k, v in choices.items() if v == SKIP}
            state.recheck = True
            st.rerun()
        return
    push = cfg.repository.push_enabled
    branch = cfg.repository.work_branch
    direct = cfg.repository.branch_mode == "direct"
    what = f"adds {plural(new, 'new image')} to {cfg.repository.assets_dir} on GitHub" if direct else (
        f"uploads {plural(new, 'new image')} to the {branch} branch") if push else (
        f"saves {plural(new, 'new image')} on the {branch} branch on this computer, without uploading")
    st.subheader("6. Confirm and upload")
    st.caption("Nothing has been uploaded yet. " + (f"Confirming {what} and makes an updated copy of your book. " if new else
                "Confirming makes an updated copy of your book. ") + "Your original file is not changed."
               + (" Links that need attention stay as they are." if waiting else ""))
    checked = st.checkbox("I checked the images, names and places. They are right.",
                          key=f"checked_{state.version}", disabled=not ready)
    label = f"Upload {plural(new, 'image')} and update my book" if new and push else "Update my book"
    if st.button(label, type="primary", disabled=not (ready and checked)):
        if cfg.naming.strategy != naming.strategy:
            saved = current_config()  # remember the choice for next time
            saved.naming.strategy = naming.strategy
            save_config(saved, CONFIG_PATH)
        state.problem = None
        start_job("execute", cfg, lambda engine: engine.execute(plan, push=push), run_id=plan.run_id)
        st.rerun()


def reject(item: PlanItem, cfg: Config) -> None:
    """The user says this is not the right image."""
    Store(cfg.workspace).remove(item.source_key)
    state.matches.pop(item.source_key, None)
    state.wrong.add(item.source_key)
    state.recheck = True
    st.rerun()


NO_IMAGE = "data:image/svg+xml;base64," + base64.b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="300" viewBox="0 0 480 300">'
    b'<rect width="480" height="300" fill="#f7d9d2"/><rect x="6" y="6" width="468" height="288" fill="none" '
    b'stroke="#a33a24" stroke-width="4" stroke-dasharray="14 10"/><text x="240" y="160" font-size="30" '
    b'font-family="Segoe UI,sans-serif" text-anchor="middle" fill="#7a2413">Image still missing</text></svg>').decode()
show_pages = components.declare_component("homebrewery_preview", path=str(VIEWER))


def preview_image(item: PlanItem, plan: Plan, cfg: Config) -> dict:
    asset = plan.assets.get(item.group) if item.group else None
    small = large_preview(cfg.workspace, item.image.sha256) if item.image else None
    facts = {"key": item.source_key, "ready": bool(item.image), "src": NO_IMAGE, "scale": 0,
             "name": asset.filename if asset else item.occurrences[0].alt or "No name yet",
             "state": item.error or "Image still missing"}
    if small:
        longest = max(item.image.width, item.image.height)
        facts |= {"src": "data:image/webp;base64," + base64.b64encode(small).decode(),
                  "scale": min(1, PREVIEW_SIZE / longest),
                  "state": "New image" if not asset or asset.is_new else "Already on GitHub"}
    return facts


def book_preview(plan: Plan, cfg: Config) -> set[str]:
    """The book as Homebrewery pages. Returns the links that can be checked there."""
    books: dict[str, Book] = {}
    for doc in plan.documents:
        if doc.doc_id in plan.scan.errors:
            continue
        numbered = [(o, n) for n, i in enumerate(plan.items) for o in i.occurrences if o.doc_id == doc.doc_id]
        if numbered and (book := read_book(doc, numbered)) and book.shown():
            books[doc.doc_id] = book
    if not books:
        return set()
    names = {d.doc_id: d.name for d in plan.documents}
    doc_id = next(iter(books))
    if len(books) > 1:
        doc_id = st.selectbox("Book to look at", list(books), format_func=names.get)
    book = books[doc_id]
    st.caption("Your book with the new images, as The Homebrewery shows it. Press Next image to go through them, "
               "or click an image to see its name." + (f" {book.note}" if book.note else ""))
    if any(host in book.style for host in cfg.sources.allowed_hosts):
        st.warning("The Style part of this book also has Midjourney links. The app does not change those, "
                   "so please replace them by hand.")
    numbers = sorted(book.shown())
    images = [preview_image(i, plan, cfg) if n in numbers else {"key": "", "src": NO_IMAGE}
              for n, i in enumerate(plan.items)]
    answer = show_pages(book=names[doc_id], text=book.text, style=book.style, renderer=book.renderer,
                        theme=book.theme, lang=book.lang, images=images, height=PREVIEW_HEIGHT,
                        version=f"{state.version} {doc_id}", key=f"pages_{state.version}_{doc_id}", default=None)
    if answer and answer["at"] != state.get("answered"):
        state.answered = answer["at"]
        item = next((i for i in plan.items if i.source_key == answer["key"]), None)
        if item and answer["action"] == "original":
            webbrowser.open(item.source_key)
        elif item and answer["action"] == "wrong" and item.image:
            reject(item, cfg)
    return {plan.items[n].source_key for b in books.values() for n in b.shown()}


def image_cards(plan: Plan, cfg: Config, on_pages: set[str]) -> None:
    """Images that are not on the pages, each beside its place in the file."""
    shown = [i for i in plan.items if i.image and i.group and i.source_key not in on_pages]
    if not shown:
        return
    if on_pages:
        st.write(f"**{plural(len(shown), 'more image')}** in the file, but not on the pages:")
    docs = {d.doc_id: d for d in plan.documents}
    texts = {d: decode_document(docs[d].data).text for d in {o.doc_id for i in shown for o in i.occurrences}}
    for n, item in enumerate(shown):
        asset = plan.assets[item.group]
        with st.container(border=True):
            picture, facts = st.columns([1, 1])
            if preview := large_preview(cfg.workspace, item.image.sha256):
                picture.image(preview, width="stretch")
            facts.markdown("**Name**")
            facts.text(asset.filename)
            facts.markdown("**Place in the book**")
            for occ in item.occurrences[:3]:
                place = place_of(texts[occ.doc_id], occ)
                where = f"{docs[occ.doc_id].name}, line {place.line}"
                facts.text(where + (f", under: {place.heading}" if place.heading else ""))
                facts.text(f"{place.before} [ THIS IMAGE ] {place.after}".strip())
            if len(item.occurrences) > 3:
                facts.caption(f"And {len(item.occurrences) - 3} more places.")
            if not asset.is_new:
                facts.caption("Already on GitHub, so it is not uploaded again.")
            for note in [*item.notes, *asset.notes]:
                facts.caption(note)
            open_, wrong = facts.columns(2)
            if open_.button("Open original", key=f"original_{state.version}_{n}", width="stretch"):
                webbrowser.open(item.source_key)
            if wrong.button("Wrong image", key=f"wrong_{state.version}_{n}", width="stretch"):
                reject(item, cfg)


def collect_images(plan: Plan, cfg: Config) -> None:
    """Open the missing images one after another and pick up each saved file."""
    if state.get("collector"):
        collector_panel()
        return
    by_list = plan.naming["strategy"] == "name_list"
    missing = [i.source_key for i in plan.items if not i.image and i.source_key not in state.skip
               and (not by_list or i.source_key in plan.names)]
    if missing:
        with st.container(border=True):
            st.markdown(f"**{plural(len(missing), 'image')} to save**")
            st.write("The app opens each image in your browser. Press **Ctrl+S**, then **Enter**. "
                     "The app picks up the file, names it and opens the next one by itself.")
            folder = st.text_input("Folder your browser saves to", str(downloads_folder()), key="save_folder")
            if st.button("Open the first image", type="primary"):
                try:
                    state.collector = Collector(missing, Path(folder.strip().strip('"')).expanduser(),
                                                Store(cfg.workspace), cfg.limits, cfg.sources.allowed_hosts)
                except MigratorError as exc:
                    st.error(str(exc))
                else:
                    webbrowser.open(state.collector.current)
                    st.rerun()


@st.fragment(run_every=1)
def collector_panel() -> None:
    job: Collector = state.collector
    if job.poll() and job.current:
        webbrowser.open(job.current)
    if not job.current:
        state.collector, state.recheck = None, True
        st.rerun()
    with st.container(border=True):
        st.progress(1 - len(job.waiting) / job.total,
                    text=f"{job.saved} of {job.total} saved. Press Ctrl+S, then Enter in your browser.")
        st.text(redact_url(job.current))
        again, skip, stop = st.columns(3)
        if again.button("Open it again", width="stretch"):
            webbrowser.open(job.current)
        if skip.button("Skip this one", width="stretch"):
            job.skip()
            if job.current:
                webbrowser.open(job.current)
            st.rerun()
        if stop.button("Stop here", width="stretch"):
            state.collector, state.recheck = None, True
            st.rerun()


def file_choices(plan: Plan, cfg: Config, local_files: list) -> tuple[dict, bool]:
    """Pick a file for images that could not be matched safely."""
    chosen = dict(state.matches) | {k: SKIP for k in state.skip}
    nameless = {i.source_key for i in plan.items if plan.naming["strategy"] == "name_list"
                and i.source_key not in plan.names}
    missing = [i for i in plan.items if (not i.image and i.source_key not in nameless) or i.source_key in chosen]
    if not missing:
        return chosen, False
    if not local_files:
        return chosen, False
    with st.expander(f"Choose files for {plural(len(missing), 'image')}", expanded=True):
        if not cfg.sources.trust_export_index and any(i.candidates for i in missing):
            st.caption("The app found likely files, but a number at the end of the filename could mean "
                       "different things.")
            if st.button("My files end in _0 to _3 for the four variations, match them all"):
                saved = current_config()
                saved.sources.trust_export_index = True
                save_config(saved, CONFIG_PATH)
                state.recheck = True
                st.rerun()
        ids = [f.file_id for f in local_files]
        label = {"": "Not chosen", SKIP: "Leave this link unchanged"}
        result = {}
        for n, item in enumerate(missing):
            alt = next((o.alt for o in item.occurrences if o.alt), "")
            title = plan.names.get(item.source_key) or alt or "Image without a name"
            options = ["", *item.candidates, *(i for i in ids if i not in item.candidates), SKIP]
            show, pick = st.columns([3, 2], vertical_alignment="bottom")
            show.text(f"{title}\n{redact_url(item.source_key)}")
            if show.button("Open image", key=f"look_{state.version}_{n}"):
                webbrowser.open(item.source_key)
            result[item.source_key] = pick.selectbox(
                f"File for image {n + 1}", options, key=f"match_{state.version}_{n}",
                index=option_index(options, chosen.get(item.source_key, "")) or 0,
                format_func=lambda v, c=tuple(item.candidates): label.get(v, f"{v} (likely)" if v in c else v))
    wanted = {k: v for k, v in result.items() if v}
    return wanted, wanted != chosen


# --- result -----------------------------------------------------------------------

def result_screen() -> None:
    cfg = current_config()
    title, back = st.columns([6, 1.6], vertical_alignment="center")
    title.title("Your updated book")
    if back.button("New book", width="stretch"):
        state.resume, state.plan, state.problem = None, None, None
        state.matches, state.skip, state.overrides, state.picked = {}, set(), {}, {}
        state.wrong = set()
        state.folders = None  # look for projects added since
        go("main")
    if state.get("problem"):
        st.error(state.problem)
    runs = [r for r in Manifest(cfg.workspace).runs() if r["payload"].get("report")]
    if not runs:
        st.info("Nothing here yet.")
        return
    ids = [r["run_id"] for r in runs]
    run_id = state.get("run_id") if state.get("run_id") in ids else ids[0]
    run = next(r for r in runs if r["run_id"] == run_id)
    report, folder = run["payload"]["report"], Path(run["payload"]["output_dir"])
    counts = report["counts"]
    waiting = any(r["status"] == "pending_deployment" for r in report["items"])
    if report["status"] == "complete":
        st.success(f"All {counts['links_replaced']} image links were updated and checked."
                   if counts["links_replaced"] else "There was nothing to update.")
    elif report["status"] in ("failed", "cancelled"):
        st.error("The update stopped before the end. Press Continue to finish it.")
    elif waiting:
        st.warning(f"{plural(counts['sources_waiting'], 'image')} uploaded, but not visible yet. "
                   + ("Merge the branch on GitHub, wait until your site updates, then press Continue."
                      if report["compare_url"] else "Wait a minute, then press Continue."))
    else:
        st.warning(f"{plural(counts['links_replaced'], 'link')} updated. {counts['links_left']} stayed unchanged.")
    for text in report["errors"]:
        st.error(text)

    files = [(d, folder / d["output"]) for d in report["documents"] if (folder / d["output"]).is_file()]
    for doc, path in files:
        if doc["error"]:
            st.error(f"{doc['name']}: {doc['error']}")
        st.download_button(f"Download {doc['name']}", path.read_bytes(), doc["output"],
                           type="primary" if doc["ready"] else "secondary", key=f"get_{run_id}_{doc['output']}")
    if report["status"] != "complete" and st.button("Continue", type="primary"):
        try:
            documents, options = Migrator(cfg).load_run(run_id)
        except MigratorError as exc:
            st.error(str(exc))
            return
        state.resume = {"run_id": run_id, "documents": documents, "options": options,
                        "project": run["payload"].get("assets_dir")}
        state.overrides, state.matches, state.skip, state.plan = dict(options.overrides), {}, set(), None
        state.problem = None
        state.pop("naming_style", None)
        go("main")
    if report["compare_url"]:
        st.link_button("Merge the new images on GitHub", report["compare_url"])
    if any("live site was not checked" in n for r in report["items"] for n in r["notes"]):
        st.caption("The links were checked in the repository, not on your live site.")

    with st.expander("Details"):
        st.dataframe([{
            "Status": STATUS_TEXT.get(r["status"], r["status"]), "Name": r["filename"] or "",
            "New link": ", ".join(dict.fromkeys(r["destination_urls"].values())), "Old link": r["source_url"],
            "Note": "; ".join(filter(None, [r["error"], *r["notes"]]))} for r in report["items"]],
            hide_index=True, width="stretch")
        for label, value in (("Branch", report["branch"]), ("Image commit", report["asset_commit"]),
                             ("Content commit", report["content_commit"])):
            if value:
                st.write(f"{label}: `{value}`")
        if folder.is_dir():
            st.download_button("Download everything, with the report (ZIP)", zip_outputs(folder),
                               f"asset-migrator-{run_id}.zip")
            for doc in report["documents"]:
                draft = folder / "not-yet-verified" / (doc["candidate"] or "")
                if doc["candidate"] and draft.is_file():
                    st.download_button(f"Download unconfirmed draft of {doc['name']}", draft.read_bytes(),
                                       f"unconfirmed-{doc['candidate']}", key=f"draft_{run_id}_{doc['candidate']}",
                                       help="Some links in this draft may not work yet.")
    if len(ids) > 1:
        when = {r["run_id"]: f"{r['created'][:16].replace('T', ' ')} UTC, "
                + ", ".join(d["name"] for d in r["payload"]["documents"]) for r in runs}
        other = st.selectbox("Earlier books", ids, index=ids.index(run_id), format_func=when.get)
        if other != run_id:
            state.run_id = other
            st.rerun()


# --- settings by hand -----------------------------------------------------------

def advanced_settings() -> None:
    try:
        cfg = current_config()
    except ConfigError as exc:
        st.error(f"{exc}\n\nFix or remove {CONFIG_PATH}.")
        return
    repo, urls, src = cfg.repository, cfg.urls, cfg.sources

    st.markdown("**Image repository**")
    kind = st.radio("Repository", ["Folder on this computer", "GitHub address"], index=1 if repo.remote else 0,
                    horizontal=True)
    if kind == "Folder on this computer":
        repo.local_clone = st.text_input("Folder of your local clone", repo.local_clone or "",
                                         placeholder=r"C:\Projects\my-site").strip().strip('"') or None
        repo.remote = None
    else:
        repo.remote = st.text_input("Address", repo.remote or "", placeholder="https://github.com/me/my-site.git").strip() or None
        repo.local_clone = None
    left, right = st.columns(2)
    repo.base_branch = left.text_input("Base branch", repo.base_branch or "", placeholder="main").strip() or None
    repo.work_branch = right.text_input("Migration branch", repo.work_branch,
                                        help="Every commit goes here. You merge it when you are ready.").strip()
    repo.assets_dir = st.text_input("Folder for images", repo.assets_dir or "",
                                    placeholder="assets/midjourney").strip().strip("/") or None
    repo.push_enabled = st.checkbox("Allow pushing the migration branch", repo.push_enabled)
    repo.commit_content = st.checkbox("Content files are in this repository, so commit the updated versions too",
                                      repo.commit_content)

    st.markdown("**New image links**")
    modes = list(URL_MODES)
    urls.mode = st.selectbox("Link type", modes, index=option_index(modes, urls.mode), format_func=URL_MODES.get,
                             placeholder="Choose how your site links to images")
    if urls.mode == "public_base":
        urls.public_base = st.text_input("Public address", urls.public_base or "",
                                         placeholder="https://assets.example.com/midjourney").strip() or None
        roots = {"assets_dir": "The image folder", "repo_root": "The top of the repository"}
        urls.public_base_maps_to = st.radio("What does this address point at?", list(roots), format_func=roots.get,
                                            index=option_index(list(roots), urls.public_base_maps_to))
        urls.allow_rewritten_bytes = st.checkbox("My host recompresses images, so accept files that are not identical",
                                                 urls.allow_rewritten_bytes)
    elif urls.mode == "relative":
        bases = {"content_file": "The content file (../assets/x.png)", "site_root": "The site root (/assets/x.png)"}
        urls.relative_to = st.radio("Relative to", list(bases), format_func=bases.get,
                                    index=option_index(list(bases), urls.relative_to))
        if urls.relative_to == "site_root":
            urls.site_root_dir = st.text_input("Folder published as the site root", urls.site_root_dir,
                                               help="Leave empty if it is the top of the repository.").strip().strip("/")
    elif urls.mode == "raw_github":
        urls.raw_repository = st.text_input("Public repository", urls.raw_repository or "",
                                            placeholder="owner/name").strip() or None
    if urls.mode in ("public_base", "raw_github"):
        left, right = st.columns(2)
        urls.verify_attempts = left.number_input("Times to check each link", 1, 20, urls.verify_attempts)
        urls.verify_wait_seconds = float(right.number_input("Seconds between checks", 0, 300,
                                                            int(urls.verify_wait_seconds)))
    with_base = replace(cfg, repository=replace(repo), urls=replace(urls))
    if not any(p.startswith("urls") for p in with_base.problems(need_naming=False)) and repo.assets_dir:
        from asset_migrator.models import Document
        from asset_migrator.url_resolver import UrlResolver

        sample = UrlResolver(with_base, None).url_for(f"{repo.assets_dir}/example.png",
                                                      Document("", "", b"", "content/home.md"))
        st.markdown(f"Example link: `{sample}`")

    st.markdown("**Where images come from**")
    src.allowed_hosts = lines_field("Hosts to replace, one per line", src.allowed_hosts)
    src.direct_download_hosts = lines_field(
        "Hosts you may download from directly, one per line", src.direct_download_hosts,
        "Leave empty to use only your own exported files. Refused downloads are reported, never worked around.")
    src.trust_export_index = st.checkbox(
        "Read a number at the end of an exported name (..._2.png) as variation 0_2", src.trust_export_index,
        help="Check this against a few of your own exports before turning it on.")
    cfg.scan.include_other_positions = st.checkbox(
        "Also replace links in other positions, such as plain links and front matter", cfg.scan.include_other_positions)
    cfg.scan.json_fields = lines_field("Only these JSON fields, one per line", cfg.scan.json_fields,
                                       "Leave empty to check every text value.", hosts=False)

    problems = cfg.problems(need_naming=False)
    for text in problems:
        st.write(f"- {text}")
    left, right = st.columns([1, 3])
    if left.button("Save settings", type="primary", disabled=bool(problems)):
        save_config(cfg, CONFIG_PATH)
        state.plan, state.notice = None, "Settings saved."
        go("main")
    if right.button("Test connection", disabled=bool(cfg.problems(need_naming=False)),
                    help="Only reads from the repository."):
        try:
            with st.spinner("Connecting"):
                facts = GitRepo(repo, cfg.workspace).check_connection()
        except MigratorError as exc:
            st.error(str(exc))
        else:
            if not facts["base_branch_found"]:
                st.error(f"Connected, but there is no branch named {repo.base_branch}.")
            else:
                st.success(f"Connected. {facts['existing_assets']} file(s) already in {repo.assets_dir}. "
                           "Permission to push is only tested by the first push.")
    st.caption(f"Settings file: {CONFIG_PATH}. Git uses the sign-in already set up on this computer; "
               "no password or token is stored here.")


def lines_field(label: str, values: list[str], help_text: str | None = None, hosts: bool = True) -> list[str]:
    text = st.text_area(label, "\n".join(values), help=help_text, height=80)
    found = [line.strip() for line in text.splitlines() if line.strip()]
    return [f.lower() for f in found] if hosts else found


# --- frame ------------------------------------------------------------------------

def main() -> None:
    st.set_page_config(page_title="Asset Migrator", page_icon=":material/photo_library:")
    collect_job()
    for name, value in (("version", 0), ("matches", {}), ("skip", set()), ("wrong", set()), ("overrides", {}), ("picked", {})):
        state.setdefault(name, value)
    try:
        cfg = current_config()
    except ConfigError as exc:
        st.error(f"{exc}\n\nFix or delete {CONFIG_PATH}.")
        return
    if not find_git():
        git_screen()
    elif state.get("view") == "setup" or not CONFIG_PATH.exists():
        setup_screen()
    elif state.get("view") == "result":
        result_screen()
    else:
        main_screen()


main()
