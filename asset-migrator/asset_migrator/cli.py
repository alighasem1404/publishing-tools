"""Command line front end. Uses the same engine as the local app.

Exit codes: 0 everything done, 1 error, 2 finished with unresolved items,
130 stopped by the user.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .config import Config, load_config, save_config
from .git_sync import GitRepo
from .models import Cancelled, MigratorError, Plan, RunResult
from .namelist import match_names, parse_name_list
from .naming import STRATEGIES, example, naming_problems
from .pipeline import Migrator, PlanOptions, make_documents
from .providers.local_files import load_path
from .reporter import item_rows, redact_url
from .scanner import source_key

YES_HELP = ("approve the generated plan without asking. It only confirms what the settings file "
            "already authorizes: it cannot turn on pushing or downloads, choose a naming style, or "
            "skip a safety check")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="asset-migrator", description="Move externally hosted images into a Git asset folder.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("--config", default="config.yaml", help="settings file (default: config.yaml)")
        sub.add_argument("--json", action="store_true", help="print machine-readable JSON")
        return sub

    scan = add("scan", "List image links from approved hosts. Changes nothing.")
    scan.add_argument("files", nargs="+")

    migrate = add("migrate", "Preview and run a migration.")
    migrate.add_argument("files", nargs="+")
    migrate.add_argument("--dry-run", action="store_true", help="show the plan only")
    migrate.add_argument("--naming", choices=list(STRATEGIES), help="naming style for this run")
    migrate.add_argument("--prefix", help="prefix for prefix_sequence")
    migrate.add_argument("--template", help="template for the template style")
    migrate.add_argument("--start", type=int, help="first number for numbered styles")
    migrate.add_argument("--name", action="append", default=[], metavar="URL=FILENAME",
                         help="filename for one image (repeatable)")
    migrate.add_argument("--name-list", nargs=2, metavar=("LINKS", "NAMES"),
                         help="two text files, one link or name per line, for the name_list style")
    migrate.add_argument("--repo-path", action="append", default=[], metavar="FILE=PATH",
                         help="where a content file lives in the repository (repeatable)")

    retry = add("retry", "Run an earlier migration again, continuing from what is finished.")
    retry.add_argument("--run-id", required=True)
    for sub in (migrate, retry):
        sub.add_argument("--images", action="append", default=[], metavar="PATH",
                         help="image file, folder or ZIP export (repeatable)")
        sub.add_argument("--match", action="append", default=[], metavar="URL=FILE",
                         help="use this supplied file for this link (repeatable)")
        sub.add_argument("--no-push", action="store_true", help="commit on this computer only")
        sub.add_argument("--yes", action="store_true", help=YES_HELP)

    add("runs", "List recent migrations.")
    add("check", "Test the settings and the repository connection (read only).")
    add("init", "Create a settings file by answering questions.")
    return parser


def _pairs(values: list[str], label: str) -> dict[str, str]:
    """Split KEY=VALUE at the last '=', since URLs may contain '='."""
    out = {}
    for value in values:
        key, sep, right = value.rpartition("=")
        if not sep or not key or not right:
            raise MigratorError(f"{label}: expected KEY=VALUE, got {value!r}")
        out[key] = right
    return out


def _by_source(cfg: Config, values: list[str], label: str) -> dict[str, str]:
    out = {}
    for url, right in _pairs(values, label).items():
        key = source_key(url, cfg.sources.allowed_hosts)
        if not key:
            raise MigratorError(f"{label}: {redact_url(url)} is not on an approved host.")
        out[key] = right
    return out


def _documents(cfg: Config, files: list[str], repo_paths: dict[str, str]):
    clone = cfg.repository.local_clone
    rows = []
    for file in files:
        path = Path(file)
        try:
            data = path.read_bytes()
        except OSError:
            raise MigratorError(f"Cannot read {file}") from None
        where = repo_paths.get(file) or repo_paths.get(path.name)
        if not where and clone and path.resolve().is_relative_to(Path(clone).resolve()):
            where = path.resolve().relative_to(Path(clone).resolve()).as_posix()
        rows.append((path.name, data, where))
    return make_documents(rows)


def _read_name_list(engine: Migrator, documents, paths, cfg: Config) -> dict[str, str]:
    if not paths:
        raise MigratorError("The name_list style needs --name-list LINKS NAMES.")
    try:
        texts = [Path(p).read_text(encoding="utf-8-sig") for p in paths]
    except (OSError, UnicodeDecodeError):
        raise MigratorError("The name list files cannot be read as UTF-8 text.") from None
    listed = parse_name_list(*texts)
    if listed.problem:
        raise MigratorError(listed.problem)
    keys = list(dict.fromkeys(o.source_key for o in engine.scan(documents).occurrences))
    match = match_names(keys, listed, cfg.sources.allowed_hosts)
    for key in match.unnamed:
        print(f"No name for {redact_url(key)}", file=sys.stderr)
    if match.left_over:
        print(f"Names not used: {', '.join(match.left_over)}", file=sys.stderr)
    return match.names


def _ask_naming(cfg: Config) -> None:
    """Required choice when neither the settings nor the command name a style."""
    print("How should image files be named?")
    keys = list(STRATEGIES)
    for i, key in enumerate(keys, 1):
        sample = "" if key in ("prefix_sequence", "template") else f"  e.g. {example(replace(cfg.naming, strategy=key))}"
        print(f"  {i}. {STRATEGIES[key]}{sample}")
    while cfg.naming.strategy is None:
        answer = input("Number: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(keys):
            cfg.naming.strategy = keys[int(answer) - 1]
    if cfg.naming.strategy == "prefix_sequence" and not cfg.naming.prefix:
        cfg.naming.prefix = input("Prefix: ").strip()
    if cfg.naming.strategy == "template" and not cfg.naming.template:
        cfg.naming.template = input("Template, e.g. {document}-{index}-{hash8}.{ext}: ").strip()


def _print_plan(plan: Plan) -> None:
    print(f"\nNaming: {STRATEGIES[plan.naming['strategy']]}")
    for row in item_rows(plan):
        target = row["asset_path"] or "-"
        print(f"  {row['source_url']}\n    -> {target}  [{row['duplicate'] or row['status']}]")
        for url in dict.fromkeys(row["destination_urls"].values()):
            print(f"       link: {url}")
        for text in [*row["notes"], *([f"PROBLEM: {row['error']}"] if row["error"] else [])]:
            print(f"       {text}")
    for item in plan.items:
        if item.candidates:
            print(f"  Possible files for {redact_url(item.source_key)}: {', '.join(item.candidates[:8])}")
    names = {d.doc_id: d.name for d in plan.documents}
    for doc_id, why in plan.scan.errors.items():
        print(f"  PROBLEM in {names[doc_id]}: {why}")
    for warning in plan.warnings:
        print(f"  Note: {warning}")
    print(f"\n{len(plan.ready)} link source(s) ready, {len(plan.unresolved)} unresolved, "
          f"{sum(a.is_new for a in plan.assets.values())} new file(s).")


def _print_result(result: RunResult) -> None:
    counts = result.report["counts"]
    print(f"\nResult: {result.status}. {counts['links_replaced']} link(s) replaced, "
          f"{counts['links_left']} left unchanged.")
    if result.branch:
        print(f"Branch: {result.branch} ({'pushed' if result.pushed else 'not pushed'})")
    if result.asset_commit:
        print(f"Image commit: {result.asset_commit}")
    if result.content_commit:
        print(f"Content commit: {result.content_commit}")
    for text in result.errors + [f"{d.name}: {d.error}" for d in result.documents if d.error]:
        print(f"PROBLEM: {text}")
    print(f"Output: {result.output_dir}")
    if result.compare_url:
        print(f"Open a pull request: {result.compare_url}")
    if result.status != "complete":
        print(f"Continue later with: asset-migrator retry --run-id {result.run_id}")


def _emit(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _migrate(args, cfg: Config) -> int:
    def progress(stage: str, done: int, total: int) -> None:
        if not args.json:
            print(f"{stage}{f' {done}/{total}' if total else ''}", file=sys.stderr)

    engine = Migrator(cfg, progress=progress)
    if args.command == "retry":
        documents, options = engine.load_run(args.run_id)
        dry_run = False
    else:
        dry_run = args.dry_run
        for name, value in (("strategy", args.naming), ("prefix", args.prefix),
                            ("template", args.template), ("start_index", args.start)):
            if value is not None:
                setattr(cfg.naming, name, value)
        if not cfg.naming.strategy:
            if args.yes or args.json or not sys.stdin.isatty():
                raise MigratorError("No naming style is set. Add --naming, or save one in the settings.")
            _ask_naming(cfg)
        documents = _documents(cfg, args.files, _pairs(args.repo_path, "--repo-path"))
        options = PlanOptions(naming=cfg.naming, overrides=_by_source(cfg, args.name, "--name"))
        if cfg.naming.strategy == "name_list":
            options.names = _read_name_list(engine, documents, args.name_list, cfg)
    options.local_files = [f for p in args.images for f in load_path(p, cfg.limits)]
    options.matches = _by_source(cfg, args.match, "--match")

    plan = engine.plan(documents, options)
    incomplete = bool(plan.unresolved or plan.scan.errors)
    if args.json and (dry_run or not args.yes):
        names = {d.doc_id: d.name for d in documents}
        _emit({"run_id": plan.run_id, "dry_run": True, "items": item_rows(plan),
               "warnings": plan.warnings,
               "document_errors": {names[k]: v for k, v in plan.scan.errors.items()}})
        return 2 if incomplete else 0
    if not args.json:
        _print_plan(plan)
    if dry_run:
        print("Dry run: the repository was not changed.")
        return 2 if incomplete else 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise MigratorError("Approval needed. Run again with --yes to approve the plan.")
        pushes = cfg.repository.push_enabled and not args.no_push
        where = f"commit to {cfg.repository.work_branch}{' and push' if pushes else ' (no push)'}"
        if input(f"Approve: {where}? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 130
    result = engine.execute(plan, push=not args.no_push)
    _emit(result.report) if args.json else _print_result(result)
    return 0 if result.status == "complete" else 2


def _scan(args, cfg: Config) -> int:
    documents = _documents(cfg, args.files, {})
    found = Migrator(cfg).scan(documents)
    names = {d.doc_id: d.name for d in documents}
    data = {
        "occurrences": [{"document": names[o.doc_id], "kind": o.kind, "alt": o.alt,
                         "url": redact_url(o.url)} for o in found.occurrences],
        "unique_sources": len({o.source_key for o in found.occurrences}),
        "skipped": [{"document": names[d], "url": redact_url(u), "reason": w}
                    for d, u, w in found.skipped],
        "errors": {names[k]: v for k, v in found.errors.items()}}
    if args.json:
        _emit(data)
    else:
        for row in data["occurrences"]:
            print(f"{row['document']}: {row['url']}  ({row['kind']})")
        for row in data["skipped"]:
            print(f"{row['document']}: left alone: {row['url']}  ({row['reason']})")
        for name, why in data["errors"].items():
            print(f"PROBLEM in {name}: {why}")
        print(f"{len(data['occurrences'])} link(s), {data['unique_sources']} distinct image(s).")
    return 2 if found.errors else 0


def _check(args, cfg: Config) -> int:
    problems = cfg.problems(need_naming=False) + naming_problems(cfg.naming)
    facts = {} if problems else GitRepo(cfg.repository, cfg.workspace).check_connection()
    if facts and not facts["base_branch_found"]:
        problems.append(f"The base branch {cfg.repository.base_branch!r} was not found.")
    if args.json:
        _emit({"problems": problems, "repository": facts})
    else:
        for key, value in facts.items():
            print(f"{key.replace('_', ' ')}: {value}")
        print("\n".join(f"PROBLEM: {p}" for p in problems) or "Settings and repository are ready.")
    return 1 if problems else 0


def _init(args) -> int:
    path = Path(args.config)
    if path.exists():
        raise MigratorError(f"{path} already exists. Edit it, or use the app's Settings screen.")
    if not sys.stdin.isatty():
        raise MigratorError("init asks questions, so it needs a terminal.")
    cfg = Config()
    repo, urls = cfg.repository, cfg.urls
    where = input("Local clone folder, or the repository's https/ssh address: ").strip().strip('"')
    if Path(where).is_dir():
        repo.local_clone = str(Path(where).resolve())
    else:
        repo.remote = where
    repo.base_branch = input("Base branch: ").strip()
    repo.assets_dir = input("Folder for images inside the repository: ").strip().strip("/")
    urls.mode = input("Link type (public_base, relative or raw_github): ").strip()
    if urls.mode == "public_base":
        urls.public_base = input("Public https address of the images: ").strip()
        urls.public_base_maps_to = input("Does it point at assets_dir or repo_root? ").strip()
    elif urls.mode == "relative":
        urls.relative_to = input("Relative to content_file or site_root? ").strip()
        if urls.relative_to == "site_root":
            urls.site_root_dir = input("Site root folder in the repository (empty for the top): ").strip().strip("/")
    elif urls.mode == "raw_github":
        urls.raw_repository = input("Public repository (owner/name): ").strip()
    hosts = input("Source hosts, separated by commas [cdn.midjourney.com]: ").strip()
    if hosts:
        cfg.sources.allowed_hosts = [h.strip().lower() for h in hosts.split(",") if h.strip()]
    _ask_naming(cfg)
    cfg.require()
    save_config(cfg, path)
    print(f"Saved {path}. Pushing and downloads are off until you turn them on in that file.")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            return _init(args)
        cfg = load_config(args.config)
        if args.command == "scan":
            return _scan(args, cfg)
        if args.command == "check":
            return _check(args, cfg)
        if args.command == "runs":
            runs = [{k: r[k] for k in ("run_id", "created", "status")} for r in Migrator(cfg).manifest.runs()]
            _emit(runs) if args.json else print(
                "\n".join(f"{r['run_id']}  {r['status']:<10} {r['created']}" for r in runs) or "No runs yet.")
            return 0
        return _migrate(args, cfg)
    except (Cancelled, KeyboardInterrupt):
        print("Stopped.", file=sys.stderr)
        return 130
    except MigratorError as exc:
        if args.json:
            _emit({"error": str(exc)})
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
