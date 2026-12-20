"""Human-readable and machine-readable results. URLs are redacted first."""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import atomic_write
from .manifest import now
from .models import Plan, RunResult, Status

REPORT_SCHEMA = 1
SECRET_RE = re.compile(
    r"sig|token|key|secret|auth|expires|credential|passw|policy|^x-amz|^x-goog|^hm$|^jwt$", re.I)


def redact_url(url: str) -> str:
    """Hide query values that could grant access."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "(invalid address)"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if any(SECRET_RE.search(k) for k, _ in pairs) or not pairs:
            query = urlencode([(k, "REDACTED" if SECRET_RE.search(k) else v) for k, v in pairs])
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def item_rows(plan: Plan) -> list[dict]:
    """One row per distinct source URL, for tables and JSON."""
    names = {d.doc_id: d.name for d in plan.documents}
    rows = []
    for item in plan.items:
        asset = plan.assets.get(item.group) if item.group else None
        rows.append({
            "source_url": redact_url(item.source_key),
            "documents": sorted({names[o.doc_id] for o in item.occurrences}),
            "occurrences": len(item.occurrences),
            "sha256": item.image.sha256 if item.image else None,
            "format": item.image.format if item.image else None,
            "origin": item.origin or None,
            "naming_strategy": asset.strategy if asset else plan.naming.get("strategy"),
            "filename": asset.filename if asset else None,
            "asset_path": asset.path if asset else None,
            "duplicate": asset.duplicate if asset else None,
            "destination_urls": {names[d]: u for d, u in asset.urls.items()} if asset else {},
            "status": item.status,
            "git_commit": asset.commit if asset else None,
            "notes": item.notes + (asset.notes if asset else []),
            "error": item.error or (asset.error if asset else None),
        })
    return rows


def build_report(result: RunResult) -> dict:
    plan = result.plan
    rows = item_rows(plan)
    new = {i.group for i in plan.ready if plan.assets[i.group].is_new}
    return {
        "schema_version": REPORT_SCHEMA,
        "run_id": result.run_id,
        "finished": now(),
        "status": result.status,
        "naming": plan.naming,
        "branch": result.branch,
        "asset_commit": result.asset_commit,
        "content_commit": result.content_commit,
        "pushed": result.pushed,
        "compare_url": result.compare_url,
        "counts": {
            "link_occurrences": sum(len(i.occurrences) for i in plan.items),
            "unique_sources": len(plan.items),
            "unique_images": len({i.image.sha256 for i in plan.items if i.image}),
            "images_added": len(new),
            "images_reused": len({i.group for i in plan.ready}) - len(new),
            "sources_replaced": sum(i.status == Status.REPLACED for i in plan.items),
            "sources_failed": sum(i.status == Status.FAILED for i in plan.items),
            "sources_waiting": sum(i.status not in (Status.REPLACED, Status.FAILED)
                                   for i in plan.items),
            "links_replaced": sum(d.replaced for d in result.documents),
            "links_left": sum(d.remaining for d in result.documents),
        },
        "documents": [{
            "name": d.name, "ready": d.ready, "links_replaced": d.replaced,
            "links_left": d.remaining, "output": Path(d.output_path).name,
            "candidate": Path(d.candidate_path).name if d.candidate_path else None,
            "repository_path": d.repo_path, "commit": d.commit, "error": d.error,
        } for d in result.documents],
        "items": rows,
        "skipped_links": [{"document": next(d.name for d in plan.documents if d.doc_id == doc),
                           "url": redact_url(url), "reason": why}
                          for doc, url, why in plan.scan.skipped],
        "document_errors": [{"name": d.name, "error": plan.scan.errors[d.doc_id]}
                            for d in plan.documents if d.doc_id in plan.scan.errors],
        "warnings": plan.warnings,
        "errors": result.errors,
    }


def _cell(value) -> str:
    text = re.sub(r"\s+", " ", str(value if value is not None else ""))
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace("`", "'")


def report_markdown(report: dict) -> str:
    counts = report["counts"]
    lines = [f"# Migration report {report['run_id']}", "",
             f"Result: **{report['status']}**  ", f"Finished: {report['finished']}", "",
             "| | |", "|---|---|"]
    lines += [f"| {key.replace('_', ' ').capitalize()} | {value} |" for key, value in counts.items()]
    lines += ["", "## Git", "", f"- Branch: {report['branch'] or 'none'}",
              f"- Image commit: {report['asset_commit'] or 'none'}",
              f"- Content commit: {report['content_commit'] or 'none'}",
              f"- Pushed: {'yes' if report['pushed'] else 'no'}"]
    if report["compare_url"]:
        lines.append(f"- Open a pull request: {report['compare_url']}")
    lines += ["", "## Files", "", "| File | Ready to use | Replaced | Left unchanged | Problem |",
              "|---|---|---|---|---|"]
    lines += [f"| {_cell(d['name'])} | {'yes' if d['ready'] else 'no'} | {d['links_replaced']} | "
              f"{d['links_left']} | {_cell(d['error'])} |" for d in report["documents"]]
    lines += ["", "## Images", "", "| Source | File | Status | New link | Detail |", "|---|---|---|---|---|"]
    for row in report["items"]:
        links = ", ".join(dict.fromkeys(row["destination_urls"].values()))
        detail = "; ".join(filter(None, [row["error"], *row["notes"]]))
        lines.append("| " + " | ".join(map(_cell, (
            row["source_url"], row["filename"], row["status"], links, detail))) + " |")
    problems = report["errors"] + report["warnings"] + [
        f"{e['name']}: {e['error']}" for e in report["document_errors"]]
    if problems:
        lines += ["", "## Problems and notes", ""] + [f"- {_cell(p)}" for p in problems]
    if report["skipped_links"]:
        lines += ["", "## Links left alone", ""] + [
            f"- {_cell(s['document'])}: {_cell(s['url'])} ({s['reason']})"
            for s in report["skipped_links"]]
    return "\n".join(lines) + "\n"


def write_reports(result: RunResult) -> None:
    result.report = build_report(result)
    folder = Path(result.output_dir)
    atomic_write(folder / "report.json",
                 json.dumps(result.report, indent=2, ensure_ascii=False).encode("utf-8"))
    atomic_write(folder / "report.md", report_markdown(result.report).encode("utf-8"))


def zip_outputs(folder: str | Path) -> bytes:
    folder, buffer = Path(folder), io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(folder).as_posix())
    return buffer.getvalue()
