"""Helper functions for the web API to keep routes clean and focused."""

import glob
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import numpy as np
from PIL import Image

from ..gallery.manager import GalleryManager
from ..gallery.thumbnails import thumb_url
from ..utils.logging import get_logger

logger = get_logger(__name__)


# Pictures she turned down. They hang on the refused wall and nowhere else.
REFUSED_PREFIX = "refused_"


def resolve_within(base: str | Path, user_path: str | Path) -> Path:
    """Resolve ``user_path`` against ``base`` and refuse anything outside it.

    Hidden files and folders are refused too: the gallery keeps its thumbnail
    cache in one. Symlinks and ``..`` are resolved before the check. An absolute
    ``user_path`` is taken as-is, so it passes only if it already lies under
    ``base``. The realpath + startswith form is the containment check CodeQL's
    py/path-injection query recognises, which ``Path.relative_to`` is not.

    Raises:
        ValueError: if the resolved path is not strictly inside ``base``.
    """
    raw = os.fspath(user_path)
    if "\x00" in raw or not raw:
        raise ValueError("invalid path")
    # Reject traversal segments in any common encoding, even where they would
    # stay inside the base, so an encoded "../" is never treated as benign.
    decoded = unquote(unquote(raw)).replace("\\", "/")
    if "\x00" in decoded or ".." in re.split(r"/+", decoded):
        raise ValueError("path traversal rejected")
    base_real = os.path.realpath(base)
    candidate = os.path.realpath(os.path.join(base_real, user_path))
    # One plain negated startswith guard, and only ``candidate`` is returned.
    # CodeQL does not treat a compound condition as a barrier, and it models
    # the FastAPI-injected base as user input, so returning ``base`` itself
    # would be an unguarded path. No caller wants the bare directory.
    if not candidate.startswith(base_real + os.sep):
        raise ValueError("path escapes base directory")
    if os.sep + "." in candidate[len(base_real) :]:
        raise ValueError("hidden path rejected")
    return Path(candidate)


def gallery_save_dir(gallery_path: str | Path, featured: bool = False) -> Path:
    """Create and return the dated upload directory, guaranteed inside the gallery.

    The location is built from the clock, never from request data. Going
    through ``resolve_within`` anyway means a symlinked month directory cannot
    redirect uploads outside the gallery.

    Raises:
        ValueError: if the directory resolves outside ``gallery_path``.
    """
    rel = datetime.now().strftime("%Y/%m")
    if featured:
        rel += "/featured"
    save_dir = resolve_within(gallery_path, rel)
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


def resolve_gallery_file_path(filename: str, gallery_path: str | Path) -> str:
    """Convert a stored filename to a gallery-relative API path."""
    gallery_base = Path(gallery_path).resolve()
    stored = Path(filename)

    if stored.is_absolute():
        try:
            return str(stored.resolve().relative_to(gallery_base)).replace("\\", "/")
        except ValueError:
            pass  # Stored path is outside the gallery; fall back to the relative form.

    rel = str(filename).replace("\\", "/").lstrip("/")
    try:
        if resolve_within(gallery_base, rel).is_file():
            return rel
    except ValueError:
        pass  # Escapes the gallery; try the basename search below.

    if stored.name:
        # glob.escape keeps "*", "?" and "[" in a stored name literal.
        for candidate in gallery_base.rglob(glob.escape(stored.name)):
            if candidate.is_file() and candidate.resolve().is_relative_to(gallery_base):
                return str(candidate.relative_to(gallery_base)).replace("\\", "/")

    return rel


def is_valid_image(img_path: Path, gallery_path: Path) -> tuple[bool, str | None]:
    """
    Check if an image is valid and should be included in results.

    Args:
        img_path: Path to the image file
        gallery_path: Base gallery path

    Returns:
        Tuple of (is_valid, reason_if_invalid)
    """
    # Skip test images
    if "/test/" in str(img_path):
        return False, "test_image"

    # Check metadata exists
    metadata_path = img_path.with_suffix(".json")
    if not metadata_path.exists():
        return False, "no_metadata"

    try:
        # Load metadata
        metadata = json.loads(metadata_path.read_text())

        # Skip images without prompts
        prompt = metadata.get("prompt", "")
        if not prompt or not prompt.strip():
            return False, "no_prompt"

        # Check if image is corrupted or mostly black
        try:
            with Image.open(img_path) as img:
                img_array = np.array(img.convert("RGB"))
                if img_array.mean() < 10:
                    return False, "black_image"
        except Exception as e:
            return False, f"corrupted: {str(e)}"

        return True, None

    except Exception as e:
        return False, f"metadata_error: {str(e)}"


def load_image_metadata(
    img_path: Path,
    gallery_path: Path,
) -> dict | None:
    """
    Load metadata for a single image.

    Args:
        img_path: Path to the image file
        gallery_path: Base gallery path

    Returns:
        Metadata dictionary or None if invalid
    """
    try:
        metadata_path = img_path.with_suffix(".json")
        metadata = json.loads(metadata_path.read_text())
        relative_path = img_path.relative_to(gallery_path)

        from ..utils.metadata_helpers import enrich_sidecar_metadata

        return {
            "path": str(relative_path),
            "filename": img_path.name,
            "prompt": metadata.get("prompt", ""),
            "created_at": metadata.get("created_at", ""),
            "featured": metadata.get("featured", False),
            "metadata": enrich_sidecar_metadata(metadata),
            "thumbnail_url": thumb_url(relative_path),
            "full_url": f"/api/images/file/{relative_path}",
        }
    except Exception as e:
        logger.warning("failed_to_load_metadata", path=str(img_path), error=str(e))
        return None


def filter_by_search(
    image_paths: list[Path],
    search_term: str,
) -> list[Path]:
    """
    Filter image paths by search term in prompts.

    Args:
        image_paths: List of image paths to filter
        search_term: Search term to look for in prompts

    Returns:
        Filtered list of image paths
    """
    filtered_paths = []
    search_lower = search_term.lower()

    for img_path in image_paths:
        metadata_path = img_path.with_suffix(".json")
        if metadata_path.exists():
            try:
                metadata = json.loads(metadata_path.read_text())
                if search_lower in metadata.get("prompt", "").lower():
                    filtered_paths.append(img_path)
            except Exception:
                continue

    return filtered_paths


def calculate_gallery_stats(gallery_manager: GalleryManager) -> dict:
    """
    Calculate comprehensive gallery statistics.

    Args:
        gallery_manager: Gallery manager instance

    Returns:
        Dictionary with statistics
    """
    all_images = gallery_manager.list_images(featured_only=False)
    featured_images = gallery_manager.list_images(featured_only=True)

    # Count unique prompts
    prompts = set()
    dates = []

    for img_path in all_images:
        metadata_path = img_path.with_suffix(".json")
        if metadata_path.exists():
            try:
                metadata = json.loads(metadata_path.read_text())
                prompt = metadata.get("prompt", "")
                if prompt:
                    prompts.add(prompt)

                created_at = metadata.get("created_at")
                if created_at:
                    dates.append(created_at)
            except Exception:
                continue

    # Date range
    date_range = {}
    if dates:
        date_range = {
            "earliest": min(dates),
            "latest": max(dates),
        }

    return {
        "total_images": len(all_images),
        "featured_images": len(featured_images),
        "total_prompts": len(prompts),
        "date_range": date_range,
    }


def calculate_gallery_stats_from_db() -> dict | None:
    """Return gallery stats from the DB inventory, or None if unavailable.

    Aligns with the DB-first `/api/images` listing so the header count matches
    what the gallery actually renders.
    """
    try:
        from ..db.models import GeneratedImage
        from ..db.session import get_db
        from ..utils.prompt_quality import is_trivial_prompt

        db_gen = get_db()
        db = next(db_gen)
        try:
            rows = db.query(GeneratedImage).all()
        finally:
            db_gen.close()

        if not rows:
            return None

        prompts: set[str] = set()
        dates: list[str] = []
        featured_count = 0
        valid_count = 0

        for row in rows:
            prompt_text = row.prompt or ""
            if is_trivial_prompt(prompt_text):
                continue
            row_path = Path(row.filename)
            if not row_path.exists():
                continue
            valid_count += 1
            if prompt_text:
                prompts.add(prompt_text)
            if row.created_at:
                dates.append(row.created_at.isoformat())
            path_featured = "featured" in row.filename.replace("\\", "/")
            if bool(row.is_featured) or path_featured:
                featured_count += 1

        date_range: dict[str, str] = {}
        if dates:
            date_range = {
                "earliest": min(dates),
                "latest": max(dates),
            }

        return {
            "total_images": valid_count,
            "featured_images": featured_count,
            "total_prompts": len(prompts),
            "date_range": date_range,
        }
    except Exception as e:
        logger.debug("gallery_stats_db_unavailable", error=str(e))
        return None
