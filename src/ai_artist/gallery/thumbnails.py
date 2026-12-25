"""Small WebP copies of gallery images, made once and kept beside the originals."""

import os
import uuid
from pathlib import Path

from PIL import Image, ImageOps

THUMB_DIR = ".thumbs"
THUMB_WIDTHS = (640, 1280)


def thumb_url(relative_path: str | Path, width: int = THUMB_WIDTHS[0]) -> str:
    """URL of the small copy of a gallery image."""
    url = f"/api/images/thumb/{Path(relative_path).as_posix()}"
    return url if width == THUMB_WIDTHS[0] else f"{url}?w={width}"


def _thumb_path(source: Path, gallery_root: Path, width: int) -> Path:
    root = gallery_root.resolve()
    relative = source.resolve().relative_to(root)
    return root / THUMB_DIR / str(width) / f"{relative}.webp"


def delete_thumbnails(source: Path, gallery_root: Path) -> None:
    """Remove the small copies of an image that is being deleted."""
    for width in THUMB_WIDTHS:
        _thumb_path(source, gallery_root, width).unlink(missing_ok=True)


def ensure_thumbnail(source: Path, gallery_root: Path, width: int) -> Path:
    """Return the cached small copy of ``source``, making it if it is missing or old.

    ``source`` must already be checked to lie inside ``gallery_root``.
    """
    target = _thumb_path(source, gallery_root, width)
    if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    # Written aside then renamed, so a second request never reads half a file.
    partial = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
    try:
        with Image.open(source) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
            image.save(partial, "WEBP", quality=80, method=4)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target
