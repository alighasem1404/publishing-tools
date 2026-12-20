"""Filename strategies. The owner always chooses one; there is no default."""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, replace
from urllib.parse import unquote, urlsplit

from .config import NamingConfig
from .models import MigratorError

STRATEGIES: dict[str, str] = {
    "original": "Preserve original filename",
    "midjourney_id": "Midjourney ID + variation",
    "document_sequence": "Source document + number",
    "alt_text": "Alt text / description",
    "prefix_sequence": "Custom prefix + number",
    "content_hash": "Content hash",
    "uuid": "UUID",
    "template": "Custom template",
    "manual": "Name each image myself",
    "name_list": "List of links and names",
}
FALLBACKS = {
    "document_sequence": "Source document + number",
    "content_hash": "Content hash",
    "original": "Original filename",
    "error": "Stop and ask me",
}
SEQUENCES = {"document_sequence", "prefix_sequence"}
PLACEHOLDERS = {"original", "document", "alt", "job_id", "variant", "index", "hash8", "date", "ext"}
EXTENSIONS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif"}
IMAGE_SUFFIX_RE = re.compile(r"\.(png|jpe?g|webp|gif)$", re.I)
RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$",
            *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
TRANSLIT = str.maketrans({
    "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O", "ł": "l",
    "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "ı": "i"})


class NamingError(MigratorError):
    pass


@dataclass(frozen=True)
class NameContext:
    original: str = ""
    listed: str = ""  # name given to this link in the user's name list
    document: str = ""
    alt: str = ""
    job_id: str = ""
    variant: str = ""
    index: int = 1  # first-appearance number within the document
    batch_index: int = 1  # first-appearance number within the whole batch
    sha256: str = ""
    date: str = ""
    uuid: str = ""
    ext: str = "png"


SAMPLE = NameContext(
    original="mountain-banner", listed="Castle gate", document="home", alt="Sunset over mountains",
    job_id="a1b2c3d4-1111-4222-8333-444455556666", variant="0_1", index=1, batch_index=1,
    sha256="b794f625a42c" + "0" * 52, date="2026-01-31",
    uuid="550e8400-e29b-41d4-a716-446655440000", ext="png")


def slugify(value: str, cfg: NamingConfig) -> str:
    """A filename stem that is safe on Windows, macOS and Linux, or ''.

    'transliterate' reduces text to ASCII (é becomes e); scripts that have no
    ASCII form become empty and use the fallback. 'keep' retains letters of
    every script in composed (NFC) form.
    """
    value = IMAGE_SUFFIX_RE.sub("", value.strip())
    if cfg.unicode == "transliterate":
        value = unicodedata.normalize("NFKD", value.translate(TRANSLIT))
        value = value.encode("ascii", "ignore").decode("ascii")
    else:
        value = unicodedata.normalize("NFC", value)
    if cfg.lowercase:
        value = value.lower()
    value = re.sub(r"['’]", "", value)
    # Marks (\u0300...) are not \w in every script, so keep them explicitly.
    value = "".join(c if c in "-_" or c.isalnum() or unicodedata.category(c).startswith("M")
                    else cfg.separator for c in value)
    value = re.sub(r"([-_])[-_]*\1|[-_]{3,}", lambda m: m.group()[0], value).strip("-_")
    value = truncate(value, cfg.max_stem_length)
    if value.lower() in RESERVED:
        value += f"{cfg.separator}image"
    return value


def name_stem(value: str, cfg: NamingConfig) -> str:
    """Filename for a real name. Scripts with no ASCII form keep their own letters."""
    if cfg.keep_names:
        return tidy_name(value, cfg)
    return slugify(value, cfg) or slugify(value, replace(cfg, unicode="keep"))


def tidy_name(value: str, cfg: NamingConfig) -> str:
    """The name as written, minus what Windows does not allow in filenames."""
    value = IMAGE_SUFFIX_RE.sub("", unicodedata.normalize("NFC", value.strip()))
    value = "".join(" " if c in '<>:"/\\|?*' or unicodedata.category(c).startswith("C") else c for c in value)
    value = truncate(" ".join(value.split()).strip("-. "), cfg.max_stem_length).rstrip(". ")
    return f"{value} image" if value.split(".")[0].lower() in RESERVED else value


def truncate(value: str, limit: int) -> str:
    # 200 bytes leaves room for suffix and extension on 255-byte filesystems.
    value = value[:limit]
    while len(value.encode("utf-8")) > 200:
        value = value[:-1]
    return value.rstrip("-_")


def validate_manual_name(name: str, ext: str, cfg: NamingConfig) -> str:
    """Check a name the user typed and give it the image's real extension."""
    stem = IMAGE_SUFFIX_RE.sub("", unicodedata.normalize("NFC", name.strip()))
    if not stem:
        raise NamingError("Enter a filename.")
    if cfg.keep_names:
        if stem != tidy_name(stem, cfg):
            raise NamingError(f"{name!r}: this is too long or has a character Windows does not allow in filenames.")
        return f"{stem}.{ext}"
    if any(c in "/\\" for c in stem):
        raise NamingError(f"{name!r}: a filename cannot contain a folder path.")
    if not all(c in "-_" or c.isalnum() or unicodedata.category(c).startswith("M") for c in stem):
        raise NamingError(f"{name!r}: use only letters, numbers, hyphens and underscores.")
    if stem[0] in "-_":
        raise NamingError(f"{name!r}: start the filename with a letter or number.")
    if stem.lower() in RESERVED:
        raise NamingError(f"{name!r} is reserved by Windows.")
    if len(stem) > cfg.max_stem_length or len(stem.encode("utf-8")) > 200:
        raise NamingError(f"{name!r} is longer than {cfg.max_stem_length} characters.")
    return f"{stem}.{ext}"


def template_problem(template: str | None) -> str | None:
    if not template:
        return "enter a template such as {document}-{index}-{hash8}.{ext}"
    if len(template) > 200:
        return "is too long"
    names = re.findall(r"\{([^{}]*)\}", template)
    unknown = [n for n in names if n not in PLACEHOLDERS]
    if unknown:
        return f"unknown placeholder {{{unknown[0]}}}"
    body = re.sub(r"\.\{ext\}$", "", template)
    if "{ext}" in body:
        return "{ext} may only appear once, at the end, as .{ext}"
    literal = re.sub(r"\{[^{}]*\}", "", body)
    if not re.fullmatch(r"[\w \-]*", literal):
        return "may contain only letters, numbers, spaces, hyphens, underscores and placeholders"
    if not re.search(r"\{[^{}]*\}", body):
        return "needs at least one placeholder"
    return None


def naming_problems(cfg: NamingConfig) -> list[str]:
    out = []
    if not cfg.strategy:
        out.append("naming.strategy: choose how image files should be named.")
    elif cfg.strategy not in STRATEGIES:
        out.append(f"naming.strategy: {cfg.strategy!r} is not one of {', '.join(STRATEGIES)}.")
    if cfg.separator not in ("-", "_"):
        out.append("naming.separator: use '-' or '_'.")
    if not 1 <= cfg.padding <= 10:
        out.append("naming.padding: use 1 to 10 digits.")
    if cfg.start_index < 0:
        out.append("naming.start_index cannot be negative.")
    if not 16 <= cfg.max_stem_length <= 180:
        out.append("naming.max_stem_length: use 16 to 180.")
    if not 8 <= cfg.hash_length <= 64:
        out.append("naming.hash_length: use 8 to 64.")
    if cfg.unicode not in ("transliterate", "keep"):
        out.append("naming.unicode: use transliterate or keep.")
    if cfg.missing_fallback not in FALLBACKS:
        out.append(f"naming.missing_fallback: use one of {', '.join(FALLBACKS)}.")
    if cfg.collision_policy not in ("hash_suffix", "next_number", "manual"):
        out.append("naming.collision_policy: use hash_suffix, next_number or manual.")
    if not out:
        if cfg.strategy == "prefix_sequence" and not slugify(cfg.prefix or "", cfg):
            out.append("naming.prefix: enter a prefix such as hero.")
        if cfg.strategy == "template" and (why := template_problem(cfg.template)):
            out.append(f"naming.template: {why}.")
    return out


def _number(index: int, cfg: NamingConfig) -> str:
    return str(cfg.start_index + index - 1).zfill(cfg.padding)


def _stem(strategy: str, ctx: NameContext, cfg: NamingConfig, notes: list[str]) -> str:
    sep = cfg.separator
    if strategy == "original":
        return slugify(ctx.original, cfg)
    if strategy == "midjourney_id":
        return slugify(f"{ctx.job_id}-{ctx.variant}", cfg) if ctx.job_id and ctx.variant else ""
    if strategy == "alt_text":
        return name_stem(ctx.alt, cfg)
    if strategy == "name_list":
        return name_stem(ctx.listed, cfg)
    if strategy == "content_hash":
        return ctx.sha256[:min(cfg.hash_length, cfg.max_stem_length)]
    if strategy == "uuid":
        return ctx.uuid
    if strategy in SEQUENCES:
        if strategy == "document_sequence":
            label, index = slugify(ctx.document, cfg) or "document", ctx.index
        else:
            label, index = slugify(cfg.prefix or "", cfg), ctx.batch_index
        number = _number(index, cfg)
        return f"{truncate(label, cfg.max_stem_length - len(number) - 1)}{sep}{number}"
    if strategy == "template":
        values = {
            "original": slugify(ctx.original, cfg), "document": slugify(ctx.document, cfg),
            "alt": slugify(ctx.alt, cfg), "job_id": slugify(ctx.job_id, cfg),
            "variant": slugify(ctx.variant, cfg), "index": _number(ctx.index, cfg),
            "hash8": ctx.sha256[:8], "date": ctx.date}
        body = re.sub(r"\.\{ext\}$", "", cfg.template or "")
        used = re.findall(r"\{(\w+)\}", body)
        missing = [n for n in dict.fromkeys(used) if not values[n]]
        if missing and cfg.missing_fallback == "error":
            return ""
        if not any(values[n] for n in used):
            return ""
        if missing:
            notes.append("left out of the name because it is missing: " + ", ".join(missing))
        return slugify(re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], body), cfg)
    raise NamingError(f"Unknown naming strategy: {strategy}")


def propose_stem(ctx: NameContext, cfg: NamingConfig) -> tuple[str, list[str]]:
    """Stem for one image plus notes for the preview. Raises if unresolved."""
    notes: list[str] = []
    if cfg.strategy == "manual":
        raise NamingError("Type a filename for this image.")
    if cfg.strategy == "name_list" and not name_stem(ctx.listed, cfg):
        raise NamingError("This link has no name yet.")
    stem = _stem(cfg.strategy or "", ctx, cfg, notes)
    if stem:
        return stem, notes
    label = STRATEGIES[cfg.strategy]
    if cfg.missing_fallback == "error":
        raise NamingError(f"No information for '{label}'. Type a filename for this image.")
    stem = _stem(cfg.missing_fallback, ctx, cfg, notes) or ctx.sha256[:cfg.hash_length]
    notes.append(f"no information for '{label}', so the fallback was used")
    return stem, notes


def unique_name(ctx: NameContext, cfg: NamingConfig, taken: set[str],
                manual: str | None = None) -> tuple[str, list[str]]:
    """Final filename that collides with nothing in `taken` (casefolded).

    Different images never share a name: a clash gets a suffix taken from the
    image's own hash, moves to the next free number, or is sent to the user.
    """
    if manual is not None:
        name = validate_manual_name(manual, ctx.ext, cfg)
        if name.casefold() in taken:
            raise NamingError(f"{name} is already used by a different image. Choose another name.")
        return name, []
    stem, notes = propose_stem(ctx, cfg)
    name = f"{stem}.{ctx.ext}"
    if name.casefold() not in taken:
        return name, notes
    if cfg.collision_policy == "manual":
        raise NamingError(f"{name} is already used by a different image. Type another name.")
    if cfg.collision_policy == "next_number" and cfg.strategy in SEQUENCES:
        for step in range(1, 100_000):
            moved = replace(ctx, index=ctx.index + step, batch_index=ctx.batch_index + step)
            candidate = f"{propose_stem(moved, cfg)[0]}.{ctx.ext}"
            if candidate.casefold() not in taken:
                return candidate, notes + [f"{name} was taken, so the next free number was used"]
    for length in (8, 16, 64):
        suffix = ctx.sha256[:length]
        candidate = f"{truncate(stem, 180 - length)}{cfg.separator}{suffix}.{ctx.ext}"
        if candidate.casefold() not in taken:
            return candidate, notes + [f"{name} was taken, so a hash suffix was added"]
    raise NamingError(f"No free filename for {name}.")


def example(cfg: NamingConfig) -> str:
    """Live sample for the settings screen."""
    if cfg.strategy == "manual":
        return "homepage-cover.png (you type each name in the preview)"
    problems = naming_problems(cfg)
    if problems:
        return problems[0].split(": ", 1)[-1]
    return f"{propose_stem(SAMPLE, cfg)[0]}.png"


def new_uuid() -> str:
    return str(uuid.uuid4())


def url_stem(url: str) -> str:
    """Filename stem of a URL path, ignoring query and fragment."""
    name = unquote(urlsplit(url).path).replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name.strip(".") else name


@dataclass(frozen=True)
class MidjourneyRef:
    job_id: str
    variant: str  # '0_1', 'grid_0', or '' when unknown
    loose_index: str = ""  # a lone trailing number, which is only a hint


def parse_midjourney(path: str) -> MidjourneyRef | None:
    """Read a job ID and variation from a URL path or an exported filename.

    Understands  <uuid>/0_1.png, <uuid>/0_1_384_N.webp, <uuid>/grid_0.png and
    ..._<uuid>_0_1.png. A lone number (..._<uuid>_1.png) is returned as a hint
    rather than a variation because its meaning is not certain.
    """
    path = unquote(path).replace("\\", "/").lower()
    ids = list(re.finditer(rf"(?<![0-9a-f]){UUID_PATTERN}(?![0-9a-f])", path))
    if not ids:
        return None
    job, rest = ids[-1].group(), path[ids[-1].end():]
    rest = re.sub(r"\.[a-z0-9]{2,5}$", "", rest).strip("/_- ")
    match = re.match(r"(\d+_\d+|grid_\d+)(?:$|[_\- ])", rest)
    if match:
        return MidjourneyRef(job, match.group(1))
    match = re.fullmatch(r"(\d)", rest)
    return MidjourneyRef(job, "", match.group(1) if match else "")
