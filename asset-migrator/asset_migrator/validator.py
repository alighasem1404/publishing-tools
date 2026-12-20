"""Decide whether bytes really are a supported image. Bytes are never changed."""

from __future__ import annotations

import hashlib
import io
import warnings

from PIL import Image, UnidentifiedImageError

from .config import LimitConfig
from .models import ImageInfo, MigratorError
from .naming import EXTENSIONS

MAX_FRAMES = 2000
GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


class ValidationError(MigratorError):
    pass


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    return None


def validate_image(data: bytes, limits: LimitConfig, content_type: str | None = None) -> ImageInfo:
    if not data:
        raise ValidationError("The file is empty.")
    if len(data) > limits.max_image_bytes:
        raise ValidationError(f"The image is larger than {limits.max_image_bytes:,} bytes.")
    fmt = sniff(data)
    if fmt is None:
        head = data[:1024].lstrip().lower()
        if head.startswith((b"<!doctype", b"<html", b"<head", b"<script")):
            raise ValidationError("A web page was returned instead of an image.")
        if b"<svg" in head:
            raise ValidationError("SVG files are not accepted because they can contain scripts.")
        raise ValidationError("Not a PNG, JPEG, WebP or GIF image.")
    declared = (content_type or "").split(";")[0].strip().lower()
    if declared not in GENERIC_TYPES:
        if {"image/jpg": "image/jpeg"}.get(declared, declared) != f"image/{fmt.lower()}":
            raise ValidationError(f"The server labelled this {declared}, but it is a {fmt} file.")
    if fmt == "PNG" and b"IEND" not in data:
        raise ValidationError("The image is damaged: the end of the file is missing.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=[fmt]) as image:
                width, height = image.size
                frames = getattr(image, "n_frames", 1)
                if width * height > limits.max_pixels:
                    raise ValidationError(f"The image is too large ({width} x {height} pixels).")
                if frames > MAX_FRAMES:
                    raise ValidationError(f"The animation has too many frames ({frames}).")
                image.load()  # decodes fully, so truncated files fail here
                if fmt in ("GIF", "WEBP"):
                    for index in range(1, frames):
                        image.seek(index)
                        image.load()
    except ValidationError:
        raise
    except Image.DecompressionBombError:
        raise ValidationError("The image has too many pixels.") from None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError,
            IndexError, TypeError, OverflowError, MemoryError) as exc:
        raise ValidationError(f"The image is damaged and cannot be read ({type(exc).__name__}).") from None
    return ImageInfo(hashlib.sha256(data).hexdigest(), fmt, EXTENSIONS[fmt], width, height, len(data))
