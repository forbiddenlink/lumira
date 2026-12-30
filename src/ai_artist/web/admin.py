"""Admin dashboard for AI Artist."""

import functools
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from ..db.models import GeneratedImage
from ..db.session import get_db
from ..gallery.thumbnails import delete_thumbnails
from ..utils.logging import get_logger
from .dependencies import GalleryPathDep, require_api_key
from .helpers import resolve_gallery_file_path, resolve_within
from .middleware import csp_nonce_context

logger = get_logger(__name__)

router = APIRouter(
    prefix="/admin", tags=["admin"], dependencies=[Depends(require_api_key)]
)

# The dashboard shell renders no data of its own, and a browser cannot attach
# an X-API-Key header to a top-level navigation -- so gating the HTML made the
# console unreachable in any deployment that actually sets keys. The shell is
# served unauthenticated and asks for the key client-side; every /admin/*
# endpoint that returns data stays behind `router`'s dependency.
shell_router = APIRouter(prefix="/admin", tags=["admin"])

# Templates ship inside the package (see [tool.setuptools.package-data]) so a
# wheel install resolves them the same way an editable checkout does.
templates_dir = Path(__file__).parent / "templates"
templates = Jinja2Templates(
    directory=str(templates_dir), context_processors=[csp_nonce_context]
)


@shell_router.get("/", response_class=HTMLResponse)
async def admin_dashboard(request: Request) -> HTMLResponse:
    """Render admin dashboard.

    Args:
        request: FastAPI request

    Returns:
        HTML response with dashboard
    """
    return templates.TemplateResponse(
        request,
        "admin/dashboard.html",
        {"title": "Admin Dashboard"},
    )


@router.get("/stats")
def get_statistics(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Get system statistics.

    Args:
        db: Database session

    Returns:
        Dict with statistics
    """
    try:
        # Total artworks
        total_artworks = db.query(GeneratedImage).count()

        # Artworks by status
        from sqlalchemy import func

        statuses = (
            db.query(GeneratedImage.status, func.count(GeneratedImage.id))
            .group_by(GeneratedImage.status)
            .all()
        )

        # Recent artworks
        recent = (
            db.query(GeneratedImage)
            .order_by(GeneratedImage.created_at.desc())
            .limit(10)
            .all()
        )

        # Top rated
        top_rated = (
            db.query(GeneratedImage)
            .filter(GeneratedImage.final_score.isnot(None))
            .order_by(GeneratedImage.final_score.desc())
            .limit(10)
            .all()
        )

        return {
            "total_artworks": total_artworks,
            "statuses": {str(row[0]): int(row[1]) for row in statuses},
            "recent": [
                {
                    "id": a.id,
                    "filename": a.filename,
                    "prompt": a.prompt,
                    "status": a.status,
                    "final_score": a.final_score,
                    "created_at": (a.created_at.isoformat() if a.created_at else None),
                }
                for a in recent
            ],
            "top_rated": [
                {
                    "id": a.id,
                    "filename": a.filename,
                    "final_score": a.final_score,
                    "prompt": (
                        a.prompt[:100] + "..." if len(a.prompt) > 100 else a.prompt
                    ),
                }
                for a in top_rated
            ],
        }

    except Exception as e:
        logger.error("stats_error", error=str(e))
        raise HTTPException(status_code=500, detail="Could not load stats") from e


@router.get("/performance")
def get_performance_metrics(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Get performance metrics.

    Returns:
        Dict with performance data
    """
    try:
        from ..monitoring.metrics import generation_requests_total

        metric_obj = generation_requests_total if generation_requests_total else None
        total_generations = 0
        if metric_obj and hasattr(metric_obj, "_value"):
            total_generations = int(metric_obj._value.get())

        # Calculate average generation duration from DB timestamps

        avg_duration_seconds: float = 0.0
        try:
            # Use the gap between adjacent created_at values as a proxy for
            # generation time (works when images are created sequentially).
            recent = (
                db.query(GeneratedImage.created_at)
                .filter(GeneratedImage.status == "curated")
                .order_by(GeneratedImage.created_at.desc())
                .limit(20)
                .all()
            )
            if len(recent) >= 2:
                timestamps = [r[0] for r in recent if r[0]]
                deltas = [
                    abs((timestamps[i] - timestamps[i + 1]).total_seconds())
                    for i in range(len(timestamps) - 1)
                    if timestamps[i] and timestamps[i + 1]
                ]
                # Filter obvious outliers (> 10 min gap means idle time not gen time)
                valid_deltas = [d for d in deltas if 0 < d < 600]
                if valid_deltas:
                    avg_duration_seconds = sum(valid_deltas) / len(valid_deltas)
        except Exception:
            pass

        return {
            "total_generations": total_generations,
            "avg_duration": round(avg_duration_seconds, 1),
            "timestamp": datetime.now().isoformat(),
        }

    except Exception as e:
        logger.error("performance_error", error=str(e))
        return {
            "total_generations": 0,
            "avg_duration": 0,
            "timestamp": datetime.now().isoformat(),
        }


@router.get("/system")
async def get_system_info() -> dict[str, Any]:
    """Get system information.

    Returns:
        Dict with system info, or ``{"available": False, "detail": ...}`` when
        psutil is absent (the gallery-only deployment installs no ML stack, and
        psutil arrives transitively through it).
    """
    try:
        import psutil

        gpu_info: dict[str, Any] = {"available": False, "device_count": 0}
        try:
            import torch

            gpu_info = {
                "available": torch.cuda.is_available(),
                "device_count": (
                    torch.cuda.device_count() if torch.cuda.is_available() else 0
                ),
                "device_name": (
                    torch.cuda.get_device_name(0) if torch.cuda.is_available() else None
                ),
                "memory_allocated": (
                    torch.cuda.memory_allocated(0) if torch.cuda.is_available() else 0
                ),
                "memory_reserved": (
                    torch.cuda.memory_reserved(0) if torch.cuda.is_available() else 0
                ),
            }
        except ImportError:
            pass

        # psutil.cpu_percent needs a sampling window to mean anything, and the
        # previous interval=1 call ran it on the event loop -- pinning every
        # other request in the process for a full second on each 30s poll.
        # A short window off-thread keeps the number honest and the loop free.
        cpu_percent = await anyio.to_thread.run_sync(
            functools.partial(psutil.cpu_percent, interval=0.3)
        )

        return {
            "available": True,
            "cpu_percent": cpu_percent,
            "memory": {
                "total": psutil.virtual_memory().total,
                "available": psutil.virtual_memory().available,
                "percent": psutil.virtual_memory().percent,
            },
            "gpu": gpu_info,
            "timestamp": datetime.now().isoformat(),
        }

    except ImportError:
        logger.info("system_info_unavailable: psutil not installed")
        return {
            "available": False,
            "detail": "Host metrics need psutil, which is not installed.",
            "timestamp": datetime.now().isoformat(),
        }

    except Exception as e:
        logger.error("system_info_error", error=str(e))
        raise HTTPException(
            status_code=500, detail="Could not read system information."
        ) from e


@router.delete("/artworks/{artwork_id}")
def delete_artwork(
    artwork_id: str,
    gallery_path: GalleryPathDep,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Delete artwork.

    Args:
        artwork_id: Artwork ID
        db: Database session

    Returns:
        Success message
    """
    try:
        artwork = (
            db.query(GeneratedImage).filter(GeneratedImage.id == artwork_id).first()
        )

        if not artwork:
            raise HTTPException(status_code=404, detail="Artwork not found")

        # Delete image file if exists
        if artwork.filename:
            relative = resolve_gallery_file_path(artwork.filename, gallery_path)
            image_path = resolve_within(gallery_path, relative)
            if image_path.is_file():
                image_path.unlink()
                delete_thumbnails(image_path, Path(gallery_path))

        db.delete(artwork)
        db.commit()

        logger.info("artwork_deleted", artwork_id=artwork_id)

        return {"message": "Artwork deleted successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("delete_error", artwork_id=artwork_id, error=str(e))
        raise HTTPException(status_code=500, detail="Could not delete artwork") from e


@router.post("/cache/clear")
async def clear_cache() -> dict[str, str]:
    """Clear application cache.

    Returns:
        Success message
    """
    try:
        from ..caching import RedisCache

        cache = RedisCache()
        cleared = await cache.clear_pattern("lumira:*")

        logger.info("cache_cleared", keys_deleted=cleared)

        return {
            "message": f"Cache cleared: {cleared} keys deleted",
        }

    except Exception as e:
        logger.error("cache_clear_error", error=str(e))
        raise HTTPException(status_code=500, detail="Could not clear cache") from e
