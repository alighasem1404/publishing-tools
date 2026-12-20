"""The migration engine: scan, plan, execute, retry.

`plan` never writes to the target repository. `execute` takes a plan the user
approved, and checks it again against the repository before writing. The UI and
the CLI both call this class and contain no migration logic of their own.
"""

from __future__ import annotations

import hashlib
import secrets
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .config import Config, NamingConfig, atomic_write, host_allowed, relative_path_problem
from .git_sync import GitError, GitRepo, Tree
from .importer import ImportSession, LocalMatcher
from .manifest import Manifest, exclusive_lock
from .models import (Cancelled, Document, DocumentResult, ImageInfo, LocalFile, MigratorError, Plan,
                     PlanAsset, PlanItem, RunResult, ScanResult, Status)
from .naming import (NameContext, NamingError, name_stem, naming_problems, new_uuid, parse_midjourney,
                     unique_name, url_stem)
from .providers.http_source import HttpFetcher
from .providers.local_files import IMAGE_EXTS
from .replacer import replace_links
from .reporter import write_reports
from .scanner import scan_document
from .url_resolver import UrlResolver
from .validator import validate_image

Progress = Callable[[str, int, int], None]
STAGES = ("Reading files", "Getting images", "Checking the repository", "Committing images",
          "Pushing", "Checking new links", "Writing updated files", "Committing content")


@dataclass
class PlanOptions:
    naming: NamingConfig | None = None  # batch override of the saved policy
    local_files: list[LocalFile] = field(default_factory=list)
    matches: dict[str, str] = field(default_factory=dict)  # source key -> LocalFile id
    skip: set[str] = field(default_factory=set)
    wrong: set[str] = field(default_factory=set)  # the image found for these is wrong
    overrides: dict[str, str] = field(default_factory=dict)  # source key -> typed filename
    session: ImportSession = field(default_factory=ImportSession)
    names: dict[str, str] = field(default_factory=dict)  # name list: source key -> name


def make_documents(files: list[tuple[str, bytes, str | None]]) -> list[Document]:
    """Documents from (name, bytes, repository path) in a fixed order, so
    numbering does not depend on the order the files were dropped in."""
    ordered = sorted(files, key=lambda f: (f[0].casefold(), f[2] or "", _digest(f[1])))
    return [Document(f"d{i}", name, data, repo_path or None)
            for i, (name, data, repo_path) in enumerate(ordered, 1)]


class Migrator:
    def __init__(self, cfg: Config, *, fetcher: HttpFetcher | None = None,
                 progress: Progress | None = None, cancelled: Callable[[], bool] | None = None):
        self.cfg = cfg
        self.fetcher = fetcher or HttpFetcher(cfg.limits)
        self.manifest = Manifest(cfg.workspace)
        self.resolver = UrlResolver(cfg, self.fetcher)
        self._progress = progress or (lambda stage, done, total: None)
        self._cancelled = cancelled or (lambda: False)

    def _step(self, stage: str, done: int = 0, total: int = 0) -> None:
        if self._cancelled():
            raise Cancelled("Stopped at your request. Finished steps are kept; use Retry to continue.")
        self._progress(stage, done, total)

    # --- scan --------------------------------------------------------------

    def scan(self, documents: list[Document]) -> ScanResult:
        self.cfg.require(need_repository=False, need_naming=False)
        result = ScanResult()
        for i, doc in enumerate(documents):
            self._step(STAGES[0], i, len(documents))
            try:
                if len(doc.data) > self.cfg.limits.max_document_bytes:
                    raise MigratorError("The file is too large.")
                part = scan_document(doc, self.cfg.sources.allowed_hosts, self.cfg.scan)
            except MigratorError as exc:
                result.errors[doc.doc_id] = str(exc)
                continue
            result.occurrences += part.occurrences
            result.skipped += part.skipped
        return result

    # --- plan --------------------------------------------------------------

    def plan(self, documents: list[Document], options: PlanOptions | None = None) -> Plan:
        """Work out everything that would happen. Makes no repository writes."""
        options = options or PlanOptions()
        naming = options.naming or self.cfg.naming
        self.cfg.require(need_naming=False)
        if problems := naming_problems(naming):
            raise MigratorError("Choose a naming style first:\n- " + "\n- ".join(problems))
        scan = self.scan(documents)
        items = self._items(scan)

        self._step(STAGES[2])
        repo = GitRepo(self.cfg.repository, self.cfg.workspace)
        repo.prepare()
        if repo.managed:
            repo.refresh()  # updates only the private copy in the workspace
        start, base = repo.start_commit(), repo.base_commit()
        tree = repo.tree(start)
        base_tree = tree if base == start else repo.tree(base)
        target = repo.target_id()
        known = self.manifest.assets(target)

        stamp = datetime.now()
        plan = Plan(f"{stamp:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}", date.today().isoformat(),
                    documents, scan, items, {}, asdict(naming), dict(options.overrides), start,
                    dict(options.names))
        self._locate_documents(plan, repo, tree, target)
        self._import(items, options, known, _NamedImages(
            naming, items, options, repo, tree, self.cfg.repository.assets_dir))
        self._assign(plan, naming, repo, tree, base_tree, known)
        for asset in plan.assets.values():
            users = {o.doc_id for i in items if i.group == asset.group for o in i.occurrences}
            asset.urls = {d.doc_id: self.resolver.url_for(asset.path, d)
                          for d in documents if d.doc_id in users}
        if scan.skipped:
            plan.warnings.append(
                f"{len(scan.skipped)} link(s) to an approved host are not image references and will "
                "stay as they are. Turn on 'other link positions' in Settings to include them.")
        if self.cfg.urls.mode != "relative" and not self.cfg.urls.verify_destination:
            plan.warnings.append("Link checking is off, so no link can be confirmed or replaced.")
        return plan

    @staticmethod
    def _items(scan: ScanResult) -> list[PlanItem]:
        by_key: dict[str, PlanItem] = {}
        for occ in scan.occurrences:
            by_key.setdefault(occ.source_key, PlanItem(occ.source_key, [])).occurrences.append(occ)
        return list(by_key.values())

    def _locate_documents(self, plan: Plan, repo: GitRepo, tree: Tree, target: str) -> None:
        """Find each document in the repository when the match is certain."""
        with_images = {o.doc_id for o in plan.scan.occurrences}
        for doc in plan.documents:
            if doc.doc_id not in with_images:
                continue
            if doc.repo_path:
                doc.repo_path = doc.repo_path.strip().replace("\\", "/")
                if why := relative_path_problem(doc.repo_path):
                    raise MigratorError(f"{doc.name}: the repository path {why}.")
                if self.cfg.repository.commit_content and self._content_state(
                        repo, tree, target, doc.repo_path, doc.data) is None:
                    plan.warnings.append(
                        f"{doc.repo_path} in the repository is missing or differs from the file you "
                        "supplied, so the updated file will be exported but not committed.")
                continue
            lf = doc.data.replace(b"\r\n", b"\n")
            ids = {repo.blob_id(v) for v in (doc.data, lf, lf.replace(b"\n", b"\r\n"))}
            ours = self.manifest.content_paths(target, _digest(doc.data))
            same = [p for p in tree.files if PurePosixPath(p).name == doc.name]
            certain = [p for p in same if tree.blob(p) in ids or (
                p in ours and self._content_state(repo, tree, target, p, doc.data) is not None)]
            if len(certain) == 1:
                doc.repo_path = certain[0]
            elif self.resolver.needs_content_location:
                hint = f" Files with this name: {', '.join(same[:5])}." if same else ""
                raise MigratorError(f"{doc.name}: enter where this file is in the repository "
                                    f"(for example content/{doc.name}).{hint}")
            elif self.cfg.repository.commit_content:
                plan.warnings.append(f"{doc.name} was not matched to a file in the repository, so it "
                                     "will be exported but not committed.")

    def _content_state(self, repo: GitRepo, tree: Tree, target: str, path: str,
                       data: bytes) -> bytes | None:
        """Repository bytes, if they equal the input or our own earlier output."""
        blob = tree.blob(path)
        if not blob or tree.files[path][0] not in ("100644", "100755"):
            return None
        current = repo.read_blob(blob)
        if _digest(current) == _digest(data) or self.manifest.is_content_output(
                target, path, _digest(data), _digest(current)):
            return current
        return None

    # --- importing images ---------------------------------------------------

    def _import(self, items: list[PlanItem], options: PlanOptions, known: dict[str, dict],
                named: "_NamedImages") -> None:
        tree = named.tree
        matcher = LocalMatcher(options.local_files, self.cfg.sources.trust_export_index)
        to_download: list[PlanItem] = []
        for i, item in enumerate(items):
            self._step(STAGES[1], i, len(items))
            key = item.source_key
            if key in options.skip:
                self._fail(item, "Skipped at your request.")
            elif key in options.matches:
                file = matcher.files.get(options.matches[key])
                if file:
                    self._use_file(item, file, "matched by you")
                else:
                    self._fail(item, f"The chosen file is missing: {options.matches[key]}")
            elif key in options.wrong:
                self._fail(item, "You marked the image as wrong. Save or choose the right one.")
            elif named.from_list and (file := named.local_file(key)):
                self._use_file(item, file, "matched by name")
            elif named.replaces_earlier(key, self.manifest, known):
                self._use_file(item, named.repo_file(key), "matched by name")
            elif self._use_earlier(item, known, tree):
                pass
            else:
                match = matcher.match(key)
                if match.file:
                    self._use_file(item, match.file, "matched by Midjourney ID")
                    continue
                if file := named.local_file(key) or named.repo_file(key):
                    self._use_file(item, file, "matched by name")
                    continue
                item.candidates = match.candidates
                if key in options.session.images:
                    item.image, item.origin = options.session.images[key]
                    item.status = Status.IMPORTED
                elif key in options.session.failures:
                    self._fail(item, options.session.failures[key])
                elif host_allowed(urlsplit(key).hostname, self.cfg.sources.direct_download_hosts):
                    to_download.append(item)
                else:
                    self._fail(item, match.note or named.hint(key))
        self._download(to_download, options.session)

    @staticmethod
    def _fail(item: PlanItem, why: str) -> None:
        item.status, item.error = Status.FAILED, why

    def _store(self, data: bytes, content_type: str | None = None) -> ImageInfo:
        info = validate_image(data, self.cfg.limits, content_type)
        self.manifest.store_image(info, data)
        return info

    def _use_file(self, item: PlanItem, file: LocalFile, how: str) -> None:
        try:
            item.image = self._store(file.read())
        except (MigratorError, OSError) as exc:
            detail = str(exc) if isinstance(exc, MigratorError) else "The file cannot be read."
            self._fail(item, f"{file.name}: {detail}")
            return
        item.origin, item.local_name = f"local file, {how}", file.name
        item.status = Status.IMPORTED

    def _use_earlier(self, item: PlanItem, known: dict[str, dict], tree: Tree) -> bool:
        """Reuse the image this URL was mapped to in an earlier run."""
        row = self.manifest.source(item.source_key)
        image = self.manifest.image(row["sha256"]) if row else None
        if not image:
            return False
        present = any(a["sha256"] == image.sha256 and a["blob"]
                      and tree.blob(a["path"]) == a["blob"] for a in known.values())
        if not present and self.manifest.image_bytes(image.sha256) is None:
            return False
        item.image, item.origin, item.local_name = image, "earlier migration", row["local_name"] or ""
        item.status = Status.REUSED
        return True

    def _download(self, items: list[PlanItem], session: ImportSession) -> None:
        def fetch(item: PlanItem):
            if self._cancelled():
                return None
            try:
                got = self.fetcher.get(item.source_key, self.cfg.sources.direct_download_hosts)
                return self._store(got.data, got.content_type)
            except MigratorError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=self.cfg.limits.concurrency) as pool:
            for i, (item, got) in enumerate(zip(items, pool.map(fetch, items)), 1):
                self._step(STAGES[1], i, len(items))
                if isinstance(got, ImageInfo):
                    item.image, item.origin, item.status = got, "download", Status.IMPORTED
                    session.images[item.source_key] = (got, "download")
                else:
                    session.failures[item.source_key] = got or "Stopped."
                    self._fail(item, got or "Stopped.")

    # --- naming and grouping ------------------------------------------------

    def _assign(self, plan: Plan, naming: NamingConfig, repo: GitRepo, tree: Tree, base_tree: Tree,
                known: dict[str, dict]) -> None:
        folder = self.cfg.repository.assets_dir
        present = tree.in_folder(folder)
        by_blob: dict[str, str] = {}
        for path in sorted(present, reverse=True):
            by_blob[present[path]] = path
        taken = {PurePosixPath(p).name.casefold() for t in (tree, base_tree)
                 for p in t.in_folder(folder) if "/" not in p[len(folder) + 1:]}
        # A subfolder blocks a file of the same name.
        taken |= {p[len(folder) + 1:].split("/")[0].casefold() for p in present
                  if "/" in p[len(folder) + 1:]}
        contexts = self._contexts(plan)

        waiting: dict[str, list[PlanItem]] = {}
        for item in plan.items:
            if not item.image:
                continue
            sha = item.image.sha256
            group = sha if naming.deduplicate_by_hash else f"{sha}:{item.source_key}"
            row = known.get(group)
            if not row and (naming.deduplicate_by_hash or item.status == Status.REUSED):
                row = next((r for _, r in sorted(known.items()) if r["sha256"] == sha), None)
            if row and row["blob"] and tree.blob(row["path"]) == row["blob"]:
                group = row["grp"]
                plan.assets.setdefault(group, PlanAsset(
                    group, item.image, row["filename"], row["path"], row["strategy"], False,
                    "already migrated", Status.REUSED, row["blob"], row["commit_sha"]))
            elif naming.deduplicate_by_hash and (data := self.manifest.image_bytes(sha)) and (
                    path := by_blob.get(repo.blob_id(data))):
                plan.assets.setdefault(group, PlanAsset(
                    group, item.image, PurePosixPath(path).name, path, "existing file", False,
                    "already in repository", Status.REUSED, tree.blob(path)))
            else:
                waiting.setdefault(group, []).append(item)
                continue
            item.group, item.status = group, Status.REUSED

        # Names already promised to other images, even if not on this branch.
        taken |= {r["filename"].casefold() for g, r in known.items() if g not in waiting}
        manual = {g: next((plan.overrides[i.source_key] for i in items
                           if plan.overrides.get(i.source_key)), None)
                  for g, items in waiting.items()}
        for group in sorted(waiting, key=lambda g: manual[g] is None):  # typed names first
            items, row = waiting[group], known.get(group)
            first = items[0]
            try:
                if row and manual[group] is None and row["filename"].casefold() not in taken:
                    name, strategy = row["filename"], row["strategy"]
                    notes = ["put back under its earlier name"]
                else:
                    ctx = self._image_context(contexts[first.source_key], items, plan)
                    name, notes = unique_name(ctx, naming, taken, manual[group])
                    strategy = "manual" if manual[group] else naming.strategy
                path = f"{folder}/{name}"
                repo.check_free(tree, path)
            except (NamingError, GitError) as exc:
                for item in items:
                    self._fail(item, str(exc))
                continue
            taken.add(name.casefold())
            plan.assets[group] = PlanAsset(group, first.image, name, path, strategy, True, "new",
                                           notes=notes)
            for item in items:
                item.group, item.status = group, Status.PLANNED
                if item is not first:
                    item.notes.append("same image as another link, so one file is shared")

    @staticmethod
    def _contexts(plan: Plan) -> dict[str, NameContext]:
        """Numbering and alt text, taken from where each URL first appears.

        Images that cannot be imported still use up their number, so fixing
        them later does not shift the others.
        """
        contexts: dict[str, NameContext] = {}
        counters: dict[str, int] = {}
        seen: set[tuple[str, str]] = set()
        names = {d.doc_id: d.name for d in plan.documents}
        for occ in plan.scan.occurrences:
            if (occ.doc_id, occ.source_key) not in seen:
                seen.add((occ.doc_id, occ.source_key))
                counters[occ.doc_id] = counters.get(occ.doc_id, 0) + 1
            if occ.source_key not in contexts:
                contexts[occ.source_key] = NameContext(
                    document=names[occ.doc_id].rsplit(".", 1)[0], index=counters[occ.doc_id],
                    batch_index=len(contexts) + 1)
        return contexts

    def _image_context(self, ctx: NameContext, items: list[PlanItem], plan: Plan) -> NameContext:
        first = items[0]
        refs = [r for i in items for r in (parse_midjourney(urlsplit(i.source_key).path),) if r]
        ref = next((r for r in refs if r.variant), refs[0] if refs else None)
        original = url_stem(first.source_key) or first.local_name.rsplit(".", 1)[0]
        return NameContext(
            original=original, listed=next((plan.names[i.source_key] for i in items
                                            if plan.names.get(i.source_key)), ""), document=ctx.document, index=ctx.index, batch_index=ctx.batch_index,
            alt=next((o.alt for i in items for o in i.occurrences if o.alt), ""),
            job_id=ref.job_id if ref else "", variant=ref.variant if ref else "",
            sha256=first.image.sha256, date=plan.run_date, ext=first.image.ext,
            uuid=self.manifest.image_uuid(first.image.sha256, new_uuid))

    # --- execute ------------------------------------------------------------

    def execute(self, plan: Plan, *, push: bool = True) -> RunResult:
        """Carry out an approved plan.

        `push` can only narrow what the saved settings authorize.
        """
        self.cfg.require(need_naming=False)
        repo = GitRepo(self.cfg.repository, self.cfg.workspace)
        repo.prepare()
        target = repo.target_id()
        self._save_inputs(plan)
        result = RunResult(plan.run_id, "running", [], plan,
                           output_dir=str(Path(self.cfg.workspace) / "output" / plan.run_id))
        try:
            with exclusive_lock(repo.lock_path):
                self._run(plan, repo, target, push and self.cfg.repository.push_enabled, result)
        except Cancelled:
            self._finish(result, "cancelled")
            raise
        except Exception as exc:
            result.errors.append(str(exc))
            self._finish(result, "failed")
            raise
        done = all(d.ready for d in result.documents) and not result.errors and not plan.scan.errors
        self._finish(result, "complete" if done else "partial")
        return result

    def _save_inputs(self, plan: Plan) -> None:
        folder = Path(self.cfg.workspace) / "runs" / plan.run_id
        for doc in plan.documents:
            atomic_write(folder / doc.doc_id, doc.data)
        self.manifest.save_run(plan.run_id, "running", {
            "documents": [{"doc_id": d.doc_id, "name": d.name, "repo_path": d.repo_path}
                          for d in plan.documents],
            "naming": plan.naming, "overrides": plan.overrides, "names": plan.names,
            "assets_dir": self.cfg.repository.assets_dir})
        for item in plan.ready:
            self.manifest.save_source(item.source_key, item.image.sha256, item.origin, item.local_name)

    def _finish(self, result: RunResult, status: str) -> None:
        result.status = status
        write_reports(result)
        run = self.manifest.run(result.run_id)
        self.manifest.save_run(result.run_id, status, {**run["payload"], "report": result.report,
                                                       "output_dir": result.output_dir})
        self.manifest.log(result.run_id, "finish", status)

    def _run(self, plan: Plan, repo: GitRepo, target: str, push: bool, result: RunResult) -> None:
        log = lambda stage, text: self.manifest.log(plan.run_id, stage, text)  # noqa: E731
        branch = self.cfg.repository.work_branch

        self._step(STAGES[2])
        repo.refresh()
        start = repo.start_commit()
        self._recheck(plan, repo, start)

        new = [a for a in plan.assets.values() if a.is_new]
        self._step(STAGES[3], 0, len(new))
        commit, files = start, {}
        noun = "image" if len(new) == 1 else "images"
        message = f"chore(assets): migrate {len(new)} external {noun}"
        if new:
            for asset in new:
                data = self.manifest.image_bytes(asset.image.sha256)
                if data is None:
                    raise MigratorError(f"The stored copy of {asset.filename} is missing or damaged. "
                                        "Supply the image again.")
                files[asset.path] = data
            commit = repo.commit_files(start, files, message)
            log("commit", commit)
            result.branch, result.asset_commit = branch, commit
        push_failed = False
        if repo.direct and push:  # upload first: until GitHub accepts it, the commit counts for nothing
            commit, push_failed = self._push_direct(plan, repo, start, commit, files, message, result, log)
        tree = repo.tree(commit)
        for asset in plan.assets.values():
            asset.blob = tree.blob(asset.path)
            if asset.is_new:
                asset.status, asset.commit = Status.COMMITTED, commit
            self.manifest.save_asset(
                target, asset.group, sha256=asset.image.sha256, filename=asset.filename,
                path=asset.path, strategy=asset.strategy, blob=asset.blob, status=asset.status,
                commit_sha=asset.commit, branch=branch)

        if not repo.direct:
            push_failed = self._push(repo, commit, push, result, log)
        if not push_failed and result.pushed:
            for asset in new:
                asset.status = Status.PUSHED

        self._verify(plan, tree, commit, push_failed, push)
        for asset in plan.assets.values():
            self.manifest.save_asset(
                target, asset.group, status=asset.status, error=asset.error,
                url=next(iter(asset.urls.values()), None) if asset.status == Status.VERIFIED else None)
        log("verify", f"{sum(a.status == Status.VERIFIED for a in plan.assets.values())} "
                      f"of {len(plan.assets)} verified")

        self._step(STAGES[6])
        outputs = self._write_outputs(plan, result)
        log("output", result.output_dir)
        if self.cfg.repository.commit_content and not push_failed:
            self._step(STAGES[7])
            self._commit_content(plan, repo, target, commit, push, outputs, result, log)
        if result.branch and result.pushed:
            result.compare_url = repo.compare_url()

    @staticmethod
    def _recheck(plan: Plan, repo: GitRepo, start: str) -> None:
        if start == plan.base_commit:
            return
        tree = repo.tree(start)
        occupied = {p.casefold(): blob for p, blob in tree.in_folder(repo.cfg.assets_dir).items()}
        for asset in plan.assets.values():
            if asset.is_new and asset.path.casefold() in occupied or (
                    not asset.is_new and tree.blob(asset.path) != asset.blob):
                raise MigratorError("The repository changed after the preview. Preview again, then "
                                    "start the migration.")

    def _push_direct(self, plan: Plan, repo: GitRepo, start: str, commit: str, files: dict[str, bytes],
                     message: str, result: RunResult, log) -> tuple[str, bool]:
        """Add the images to the shared branch. If someone else uploaded in the
        meantime, add them on top of that; nothing on GitHub is ever replaced."""
        if commit == start:
            return commit, False
        self._step(STAGES[4])
        for _ in range(4):
            try:
                repo.push(commit)
            except GitError as exc:
                failure = exc
            else:
                result.pushed, result.asset_commit = True, commit
                log("push", commit)
                return commit, False
            repo.refresh()
            latest = repo.start_commit()
            if latest == start:
                break  # not a race, so trying again cannot help
            self._recheck(plan, repo, latest)
            start, commit = latest, repo.commit_files(latest, files, message)
        result.errors.append(f"The images could not be uploaded, so the new links are not confirmed. {failure}")
        log("push", f"failed: {failure}")
        return commit, True

    def _push(self, repo: GitRepo, commit: str, push: bool, result: RunResult, log) -> bool:
        """Push if authorized and needed. Returns True when a push failed."""
        if not push:
            return False
        if not repo.needs_push(commit):
            return False
        self._step(STAGES[4])
        try:
            repo.push(commit)
        except GitError as exc:
            result.errors.append(f"The push failed, so the new links are not confirmed. {exc}")
            log("push", f"failed: {exc}")
            return True
        result.pushed, result.branch = True, self.cfg.repository.work_branch
        log("push", commit)
        return False

    # --- verification --------------------------------------------------------

    def _verify(self, plan: Plan, tree: Tree, commit: str, push_failed: bool, push: bool) -> None:
        docs = {d.doc_id: d for d in plan.documents}
        for asset in plan.assets.values():
            asset.urls = {d: self.resolver.url_for(asset.path, docs[d], commit) for d in asset.urls}
        self._step(STAGES[5], 0, len(plan.assets))
        if self.resolver.is_relative:
            for asset in plan.assets.values():
                if push_failed and asset.is_new:
                    asset.error = "Committed on this computer, but the push failed."
                elif not asset.blob or tree.blob(asset.path) != asset.blob:
                    asset.status, asset.error = Status.FAILED, "The file is not in the repository."
                else:
                    asset.status = Status.VERIFIED
                    asset.notes.append("file confirmed in the repository; the live site was not checked")
            return
        waiting = []
        for asset in plan.assets.values():
            if asset.is_new and push_failed:
                asset.error = "Committed on this computer, but the push failed."
            elif not self.cfg.urls.verify_destination:
                asset.status, asset.error = Status.PENDING, "Link checking is off."
            elif asset.is_new and not push:
                asset.status = Status.PENDING
                asset.error = "Not pushed, so the public link cannot work yet."
            else:
                waiting.append(asset)
        self._verify_public(waiting)

    def _verify_public(self, waiting: list[PlanAsset]) -> None:
        total, attempts = len(waiting), self.cfg.urls.verify_attempts

        def check(asset: PlanAsset) -> PlanAsset | None:
            try:
                note = self.resolver.verify(next(iter(asset.urls.values())), asset.image)
            except MigratorError as exc:
                asset.status = Status.PENDING
                asset.error = f"The public link is not serving the image yet. {exc}"
                return asset
            asset.status, asset.error = Status.VERIFIED, None
            asset.notes.append(note)
            return None

        for attempt in range(attempts):
            if not waiting:
                return
            if attempt:
                self._wait(self.cfg.urls.verify_wait_seconds)
            with ThreadPoolExecutor(max_workers=self.cfg.limits.concurrency) as pool:
                waiting = [a for a in pool.map(check, waiting) if a]
            self._step(STAGES[5], total - len(waiting), total)

    def _wait(self, seconds: float) -> None:
        while seconds > 0:
            self._step(STAGES[5])
            self.fetcher.sleep(min(seconds, 1))
            seconds -= 1

    # --- output --------------------------------------------------------------

    def _write_outputs(self, plan: Plan, result: RunResult) -> dict[str, bytes]:
        folder = Path(result.output_dir)
        hosts, options = self.cfg.sources.allowed_hosts, self.cfg.scan
        used: set[str] = set()
        outputs: dict[str, bytes] = {}
        for doc in plan.documents:
            if doc.doc_id in plan.scan.errors:
                continue
            name = _free_output_name(doc.name, used)
            mine = [o for o in plan.scan.occurrences if o.doc_id == doc.doc_id]
            verified, planned = {}, {}
            for item in plan.ready:
                asset = plan.assets[item.group]
                if doc.doc_id in asset.urls:
                    planned[item.source_key] = asset.urls[doc.doc_id]
                    if asset.status == Status.VERIFIED:
                        verified[item.source_key] = asset.urls[doc.doc_id]
            error = None
            try:
                data, count = replace_links(doc, mine, verified, hosts, options)
            except MigratorError as exc:
                data, count, error = doc.data, 0, str(exc)
            outputs[doc.doc_id] = data
            atomic_write(folder / name, data)
            record = DocumentResult(doc.doc_id, doc.name, str(folder / name), count,
                                    len(mine) - count, repo_path=doc.repo_path, error=error)
            if len(planned) > len(verified) and not error:
                draft, _ = replace_links(doc, mine, planned, hosts, options)
                path = folder / "not-yet-verified" / name
                atomic_write(path, draft)
                record.candidate_path = str(path)
            result.documents.append(record)
        broken = {d.doc_id for d in result.documents if d.error}
        for item in plan.ready:
            asset = plan.assets[item.group]
            replaced = asset.status == Status.VERIFIED and not any(
                o.doc_id in broken for o in item.occurrences)
            item.status = Status.REPLACED if replaced else asset.status
        return outputs

    def _commit_content(self, plan: Plan, repo: GitRepo, target: str, start: str, push: bool,
                        outputs: dict[str, bytes], result: RunResult, log) -> None:
        tree, files, records = repo.tree(start), {}, []
        for record in result.documents:
            doc = next(d for d in plan.documents if d.doc_id == record.doc_id)
            if not doc.repo_path or not record.replaced:
                continue
            current = self._content_state(repo, tree, target, doc.repo_path, doc.data)
            if current is None:
                record.error = (f"Not committed: {doc.repo_path} in the repository differs from the "
                                "file you supplied. The updated file is in the output folder.")
                continue
            data = outputs[record.doc_id]
            if b"\r\n" not in current:
                data = data.replace(b"\r\n", b"\n")  # keep the repository's line endings
            elif b"\n" in data and b"\r\n" not in data:
                data = data.replace(b"\n", b"\r\n")
            files[doc.repo_path] = data
            records.append(record)
            self.manifest.save_content_output(target, doc.repo_path, _digest(doc.data), _digest(data))
        if not files:
            return
        noun = "file" if len(files) == 1 else "files"
        try:
            commit = repo.commit_files(start, files, f"content: use migrated images in {len(files)} {noun}")
        except GitError as exc:
            result.errors.append(f"The updated content was exported but not committed. {exc}")
            return
        if commit != start:
            result.content_commit, result.branch = commit, self.cfg.repository.work_branch
            log("content commit", commit)
        for record in records:
            record.commit = commit
        if push and repo.needs_push(commit):
            try:
                repo.push(commit)
                result.pushed = True
            except GitError as exc:
                result.errors.append(f"The updated content was committed but not pushed. {exc}")

    # --- retry ----------------------------------------------------------------

    def load_run(self, run_id: str) -> tuple[list[Document], PlanOptions]:
        """Inputs and naming choices of an earlier run, ready to plan again.

        Finished work is found through the manifest and the repository, so a
        retry continues from wherever the earlier run stopped.
        """
        run = self.manifest.run(run_id)
        if not run:
            raise MigratorError(f"Run not found: {run_id}")
        folder = Path(self.cfg.workspace) / "runs" / run_id
        payload = run["payload"]
        try:
            documents = [Document(d["doc_id"], d["name"], (folder / d["doc_id"]).read_bytes(),
                                  d["repo_path"]) for d in payload["documents"]]
        except FileNotFoundError:
            raise MigratorError(f"The saved files of run {run_id} are missing.") from None
        return documents, PlanOptions(naming=NamingConfig(**payload["naming"]),
                                      overrides=payload["overrides"], names=payload.get("names", {}))


class _NamedImages:
    """Finds the image for a link by the exact name the user gave it.

    The name comes from the name list or the alt text. Only a full match that
    fits one link and one file counts; a similar name never does.
    """

    def __init__(self, naming: NamingConfig, items: list[PlanItem], options: PlanOptions,
                 repo: GitRepo, tree: Tree, folder: str):
        self.naming, self.repo, self.tree = naming, repo, tree
        self.from_list = naming.strategy == "name_list"
        names: dict[str, str] = {}
        if self.from_list:
            names = options.names
        elif naming.strategy == "alt_text":
            names = {i.source_key: next((o.alt for o in i.occurrences if o.alt), "") for i in items}
        self.shown = {k: name_stem(n, naming) for k, n in names.items()}
        self.wanted = {k: self._stem(n) for k, n in names.items()}
        counts = Counter(self.wanted.values())
        self.wanted = {k: s for k, s in self.wanted.items() if s and counts[s] == 1}
        self.local = self._index((f.name, f) for f in options.local_files) if self.wanted else {}
        self.stored = self._index((p, p) for p in tree.in_folder(folder)) if self.wanted else {}

    def _stem(self, name: str) -> str:
        """Form used for comparing: capitals, spaces and dashes do not matter."""
        return name_stem(name, replace(self.naming, keep_names=False))

    def _index(self, rows) -> dict[str, list]:
        out: dict[str, list] = {}
        for path, value in rows:
            name = PurePosixPath(path).name
            if PurePosixPath(name).suffix.lower() in IMAGE_EXTS:
                out.setdefault(self._stem(name), []).append(value)
        return out

    def local_file(self, key: str) -> LocalFile | None:
        found = self.local.get(self.wanted.get(key, ""), [])
        return found[0] if len(found) == 1 else None

    def repo_file(self, key: str) -> LocalFile | None:
        found = self.stored.get(self.wanted.get(key, ""), [])
        if len(found) != 1:
            return None
        blob = self.tree.blob(found[0])
        return LocalFile(found[0], PurePosixPath(found[0]).name, 0, lambda: self.repo.read_blob(blob))

    def replaces_earlier(self, key: str, manifest: Manifest, known: dict[str, dict]) -> bool:
        """The list now names a different stored image than the earlier run used."""
        row = manifest.source(key)
        if not self.from_list or not row or not self.repo_file(key):
            return False
        stems = [self._stem(a["filename"]) for a in known.values() if a["sha256"] == row["sha256"]]
        wanted = self.wanted[key]
        return bool(stems) and not any(s == wanted or s.startswith(f"{wanted}{self.naming.separator}")
                                       for s in stems)

    def hint(self, key: str) -> str:
        if stem := self.shown.get(key):
            return f"No image yet. It will be named {stem}."
        return "No image yet."


def _digest(data: bytes) -> str:
    """Content identity that ignores Windows/Unix line ending differences."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _free_output_name(name: str, used: set[str]) -> str:
    name = PurePosixPath(name.replace("\\", "/")).name
    stem, dot, ext = name.rpartition(".")
    candidate, n = name, 1
    while candidate.casefold() in used:
        n += 1
        candidate = f"{stem}-{n}{dot}{ext}"
    used.add(candidate.casefold())
    return candidate

