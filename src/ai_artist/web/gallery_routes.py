"""Community Gallery API routes - public sharing, likes, comments."""

import json
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from slowapi import Limiter
from sqlalchemy import String, and_, case, func, or_
from sqlalchemy.orm import Session

from ..db.models import (
    CollectionArtwork,
    GalleryCollection,
    GalleryComment,
    GalleryLike,
    GalleryShare,
    GeneratedImage,
)
from ..db.session import get_db
from ..utils.logging import get_logger
from .dependencies import GalleryPathDep, GenerationAuthDep
from .helpers import REFUSED_PREFIX, resolve_within
from .rate_limit import RATE_LIMIT_ENABLED, client_ip

logger = get_logger(__name__)

# Rate limiter
limiter = Limiter(key_func=client_ip, enabled=RATE_LIMIT_ENABLED)

# Create router
router = APIRouter(prefix="/api/gallery", tags=["gallery"])

# Type alias for cleaner dependency injection
DbSession = Annotated[Session, Depends(get_db)]


# === Pydantic Models ===


class GalleryImageResponse(BaseModel):
    """Public gallery image response."""

    id: int
    share_id: str
    filename: str
    prompt: str
    model_id: str
    tags: list[str]
    created_at: str
    like_count: int
    comment_count: int
    share_count: int
    view_count: int
    is_featured: bool
    aesthetic_score: float | None = None
    metadata: dict | None = None


class GalleryListResponse(BaseModel):
    """Paginated list of gallery images."""

    total: int
    page: int
    per_page: int
    images: list[GalleryImageResponse]


class LikeResponse(BaseModel):
    """Response after liking/unliking an image."""

    success: bool
    liked: bool
    like_count: int


class CommentCreate(BaseModel):
    """Request to create a comment."""

    text: str = Field(..., min_length=1, max_length=500)
    display_name: str = Field(default="Anonymous", max_length=50)


class CommentResponse(BaseModel):
    """Single comment response."""

    id: int
    display_name: str
    text: str
    created_at: str


class CommentListResponse(BaseModel):
    """List of comments for an image."""

    total: int
    comments: list[CommentResponse]


class ShareRequest(BaseModel):
    """Request to track a share."""

    platform: str = Field(
        ...,
        pattern="^(twitter|facebook|pinterest|instagram|bluesky|link)$",
    )


class ShareResponse(BaseModel):
    """Response after tracking a share."""

    success: bool
    share_count: int
    share_url: str


class PublishRequest(BaseModel):
    """Request to publish an image to gallery."""

    image_id: int | None = None
    path: str | None = None

    @model_validator(mode="after")
    def require_identifier(self) -> "PublishRequest":
        if self.image_id is None and not self.path:
            raise ValueError("Either image_id or path is required")
        return self


class PublishResponse(BaseModel):
    """Response after publishing."""

    success: bool
    share_id: str
    share_url: str


# === Helper Functions ===


def get_session_id(request: Request) -> str:
    """Get or create anonymous session ID from cookies/headers."""
    session_id: str | None = request.cookies.get("gallery_session")
    if not session_id:
        session_id = request.headers.get("X-Gallery-Session")
    if not session_id:
        session_id = secrets.token_urlsafe(32)
    return str(session_id)


def generate_share_id() -> str:
    """Generate a short unique share ID."""
    return secrets.token_urlsafe(8)[:12]


def _sanitize_text(text: str) -> str:
    """Escape user-supplied text so stored comments can't inject HTML/script.

    Prefers ``markupsafe.escape`` when available (same engine Jinja uses),
    falling back to the stdlib ``html.escape``.
    """
    try:
        from markupsafe import escape  # noqa: PLC0415

        return str(escape(text))
    except ImportError:  # pragma: no cover - markupsafe ships with FastAPI/Jinja
        import html  # noqa: PLC0415

        return html.escape(text)


# Anonymous comments with links are almost always spam, and nobody reviews
# them before they are public.
_LINK_PATTERN = re.compile(r"(https?://|www\.)", re.IGNORECASE)


def _comment_rejection(*fields: str) -> str | None:
    """Return why a comment is refused, or None when it may be stored."""
    from ..core.moderation import check_prompt  # noqa: PLC0415

    for field in fields:
        if _LINK_PATTERN.search(field):
            return "Comments cannot contain links."
        allowed, _reason = check_prompt(field)
        if not allowed:
            return "This comment was blocked by the content filter."
    return None


def _refuse_rejected(image: GeneratedImage) -> None:
    """Publishing is public, so it must never surface work the curator rejected."""
    if image.status == "rejected":
        raise HTTPException(status_code=404, detail="Image not found")


def _resolve_image_for_publish(
    db: Session,
    gallery_path: str,
    image_id: int | None,
    path: str | None,
) -> GeneratedImage:
    """Find or create a GeneratedImage row for publishing."""
    if image_id is not None:
        image = db.query(GeneratedImage).filter(GeneratedImage.id == image_id).first()
        if not image:
            raise HTTPException(status_code=404, detail="Image not found")
        _refuse_rejected(image)
        return cast(GeneratedImage, image)

    if not path:
        raise HTTPException(
            status_code=400, detail="Either image_id or path is required"
        )

    # Absolute paths and traversal are rejected by resolve_within, not stripped.
    rel = path.replace("\\", "/")
    try:
        full_path = resolve_within(gallery_path, rel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid image path") from exc
    gallery_base = Path(os.path.realpath(gallery_path))

    publishable = full_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    if not publishable or full_path.name.startswith(REFUSED_PREFIX):
        raise HTTPException(status_code=400, detail="This file cannot be published")

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="Image file not found")

    candidates = {
        str(full_path),
        rel,
        str(gallery_base / rel),
        full_path.name,
    }
    image = (
        db.query(GeneratedImage)
        .filter(GeneratedImage.filename.in_(list(candidates)))
        .first()
    )
    if not image:
        image = (
            db.query(GeneratedImage)
            .filter(GeneratedImage.filename.like(f"%{full_path.name}"))
            .first()
        )

    if not image:
        meta_path = full_path.with_suffix(".json")
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
            except json.JSONDecodeError:
                meta = {}

        inner_meta = meta.get("metadata", meta)
        if not isinstance(inner_meta, dict):
            inner_meta = meta if isinstance(meta, dict) else {}

        model_id = inner_meta.get("model", meta.get("model", "unknown"))
        image = GeneratedImage(
            filename=str(full_path),
            prompt=str(meta.get("prompt", "")),
            model_id=str(model_id) if model_id else "unknown",
            generation_params=inner_meta,
        )
        db.add(image)
        db.flush()

    _refuse_rejected(image)
    return cast(GeneratedImage, image)


def _mood_is(mood: str) -> Any:
    """SQL condition: the artwork was made in ``mood`` (portable JSON lookup)."""
    return GeneratedImage.generation_params["mood"].as_string() == mood


def _has_tag(tag: str) -> Any:
    """SQL condition: ``tag`` is one whole element of the JSON ``tags`` array.

    Matches the quoted JSON string, so "abstract" does not match "abstractionist".
    """
    needle = (
        json.dumps(tag).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return GeneratedImage.tags.cast(String).like(f"%{needle}%", escape="\\")


def _as_str_list(value: Any) -> list[str]:
    """Convert unknown JSON-like value to a list of strings."""
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item is not None]


def _as_dict(value: Any) -> dict[str, Any] | None:
    """Convert unknown JSON-like value to a dictionary when possible."""
    if isinstance(value, dict):
        return value
    return None


def image_to_response(image: GeneratedImage) -> GalleryImageResponse:
    """Convert database model to response."""
    from ai_artist.utils.metadata_helpers import enrich_generation_metadata

    image_obj = cast(Any, image)
    return GalleryImageResponse(
        id=int(image_obj.id),
        share_id=str(image_obj.share_id or ""),
        filename=str(image_obj.filename),
        prompt=str(image_obj.prompt),
        model_id=str(image_obj.model_id),
        tags=_as_str_list(image_obj.tags),
        created_at=image_obj.created_at.isoformat() if image_obj.created_at else "",
        like_count=int(image_obj.like_count or 0),
        comment_count=int(image_obj.comment_count or 0),
        share_count=int(image_obj.share_count or 0),
        view_count=int(image_obj.view_count or 0),
        is_featured=bool(image_obj.is_featured),
        aesthetic_score=(
            float(image_obj.aesthetic_score)
            if image_obj.aesthetic_score is not None
            else None
        ),
        metadata=enrich_generation_metadata(
            _as_dict(image_obj.generation_params),
            status=str(image_obj.status) if image_obj.status else None,
        ),
    )


# === Routes ===


@router.get("/public", response_model=GalleryListResponse)
@limiter.limit("60/minute")
def list_public_images(
    request: Request,
    db: DbSession,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    sort: str = Query("newest", pattern="^(newest|popular|trending|featured)$"),
    tag: str | None = None,
    mood: str | None = None,
    search: str | None = None,
) -> GalleryListResponse:
    """List public gallery images with filtering and sorting."""
    query = db.query(GeneratedImage).filter(
        GeneratedImage.is_public.is_(True)
    )  # noqa: E712

    # Apply filters
    if tag:
        query = query.filter(_has_tag(tag))
    if mood:
        query = query.filter(_mood_is(mood))
    if search:
        query = query.filter(
            or_(
                GeneratedImage.prompt.ilike(f"%{search}%"),
                _has_tag(search),
            )
        )

    # Apply sorting
    if sort == "newest":
        query = query.order_by(GeneratedImage.created_at.desc())
    elif sort == "popular":
        query = query.order_by(GeneratedImage.like_count.desc())
    elif sort == "trending":
        # Trending: recent + engagement
        query = query.order_by(
            (GeneratedImage.like_count + GeneratedImage.view_count).desc(),
            GeneratedImage.created_at.desc(),
        )
    elif sort == "featured":
        query = query.filter(GeneratedImage.is_featured == True).order_by(  # noqa: E712
            GeneratedImage.created_at.desc()
        )

    # Get total count
    total = query.count()

    # Apply pagination
    offset = (page - 1) * per_page
    images = query.offset(offset).limit(per_page).all()

    return GalleryListResponse(
        total=total,
        page=page,
        per_page=per_page,
        images=[image_to_response(img) for img in images],
    )


@router.get("/image/{share_id}", response_model=GalleryImageResponse)
@limiter.limit("120/minute")
def get_image_by_share_id(
    request: Request,
    share_id: str,
    db: DbSession,
) -> GalleryImageResponse:
    """Get a single image by its share ID and increment view count."""
    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    # Increment view count atomically (avoids lost updates under concurrency)
    image_obj = cast(Any, image)
    db.query(GeneratedImage).filter(GeneratedImage.id == image_obj.id).update(
        {GeneratedImage.view_count: func.coalesce(GeneratedImage.view_count, 0) + 1},
        synchronize_session=False,
    )
    db.commit()
    db.refresh(image)

    return image_to_response(image_obj)


@router.post("/image/{share_id}/like", response_model=LikeResponse)
@limiter.limit("30/minute")
def toggle_like(
    request: Request,
    share_id: str,
    db: DbSession,
) -> LikeResponse:
    """Like or unlike an image (toggle)."""
    session_id = get_session_id(request)

    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)

    # Check if already liked
    existing_like = (
        db.query(GalleryLike)
        .filter(
            GalleryLike.image_id == image_obj.id,
            GalleryLike.session_id == session_id,
        )
        .first()
    )

    if existing_like:
        # Unlike (atomic decrement, floored at 0)
        db.delete(existing_like)
        db.query(GeneratedImage).filter(GeneratedImage.id == image_obj.id).update(
            {
                GeneratedImage.like_count: case(
                    (GeneratedImage.like_count > 0, GeneratedImage.like_count - 1),
                    else_=0,
                )
            },
            synchronize_session=False,
        )
        liked = False
    else:
        # Like (atomic increment)
        new_like = GalleryLike(image_id=image_obj.id, session_id=session_id)
        db.add(new_like)
        db.query(GeneratedImage).filter(GeneratedImage.id == image_obj.id).update(
            {
                GeneratedImage.like_count: func.coalesce(GeneratedImage.like_count, 0)
                + 1
            },
            synchronize_session=False,
        )
        liked = True

    db.commit()
    db.refresh(image)

    # Feed AdaptiveLearner only on like (not unlike) so gallery taste steers style
    if liked:
        try:
            from ai_artist.learning import FeedbackSignal, get_adaptive_learner

            gen_params = image_obj.generation_params or {}
            get_adaptive_learner().record_feedback(
                FeedbackSignal(
                    artwork_id=str(image_obj.filename or share_id),
                    user_action="like",
                    prompt=str(image_obj.prompt or ""),
                    model_id=str(image_obj.model_id or "unknown"),
                    mood=(
                        gen_params.get("mood") if isinstance(gen_params, dict) else None
                    ),
                    generation_params=(
                        gen_params if isinstance(gen_params, dict) else {}
                    ),
                )
            )
        except Exception as learn_err:
            logger.debug("gallery_like_learner_failed", error=str(learn_err))

    return LikeResponse(
        success=True,
        liked=liked,
        like_count=int(image_obj.like_count or 0),
    )


@router.get("/image/{share_id}/like-status")
@limiter.limit("120/minute")
def get_like_status(
    request: Request,
    share_id: str,
    db: DbSession,
) -> dict[str, Any]:
    """Check if current session has liked an image."""
    session_id = get_session_id(request)

    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)

    existing_like = (
        db.query(GalleryLike)
        .filter(
            GalleryLike.image_id == image_obj.id,
            GalleryLike.session_id == session_id,
        )
        .first()
    )

    return {"liked": existing_like is not None}


@router.post("/image/{share_id}/comment", response_model=CommentResponse)
@limiter.limit("10/minute")
def add_comment(
    request: Request,
    share_id: str,
    comment: CommentCreate,
    db: DbSession,
) -> CommentResponse:
    """Add a comment to an image."""
    session_id = get_session_id(request)

    rejection = _comment_rejection(comment.text, comment.display_name)
    if rejection:
        raise HTTPException(status_code=422, detail=rejection)

    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)

    new_comment = GalleryComment(
        image_id=image_obj.id,
        session_id=session_id,
        display_name=_sanitize_text(comment.display_name.strip()) or "Anonymous",
        text=_sanitize_text(comment.text.strip()),
    )
    db.add(new_comment)
    image_obj.comment_count = int(image_obj.comment_count or 0) + 1
    db.commit()
    db.refresh(new_comment)
    comment_obj = cast(Any, new_comment)

    return CommentResponse(
        id=int(comment_obj.id),
        display_name=str(comment_obj.display_name),
        text=str(comment_obj.text),
        created_at=comment_obj.created_at.isoformat(),
    )


@router.get("/image/{share_id}/comments", response_model=CommentListResponse)
@limiter.limit("60/minute")
def get_comments(
    request: Request,
    share_id: str,
    db: DbSession,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=50),
) -> CommentListResponse:
    """Get comments for an image."""
    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)
    total = (
        db.query(GalleryComment).filter(GalleryComment.image_id == image_obj.id).count()
    )

    offset = (page - 1) * per_page
    comments = (
        db.query(GalleryComment)
        .filter(GalleryComment.image_id == image_obj.id)
        .order_by(GalleryComment.created_at.desc())
        .offset(offset)
        .limit(per_page)
        .all()
    )

    comment_items: list[CommentResponse] = []
    for comment_row in comments:
        comment_obj = cast(Any, comment_row)
        comment_items.append(
            CommentResponse(
                id=int(comment_obj.id),
                display_name=str(comment_obj.display_name),
                text=str(comment_obj.text),
                created_at=comment_obj.created_at.isoformat(),
            )
        )

    return CommentListResponse(
        total=total,
        comments=comment_items,
    )


@router.post("/image/{share_id}/share", response_model=ShareResponse)
@limiter.limit("30/minute")
def track_share(
    request: Request,
    share_id: str,
    share_req: ShareRequest,
    db: DbSession,
) -> ShareResponse:
    """Track when an image is shared to a platform."""
    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
            GeneratedImage.is_public.is_(True),  # noqa: E712
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)

    new_share = GalleryShare(
        image_id=image_obj.id,
        platform=share_req.platform,
    )
    db.add(new_share)
    image_obj.share_count = int(image_obj.share_count or 0) + 1
    db.commit()

    # Generate platform-specific share URL
    base_url = str(request.base_url).rstrip("/")
    share_url = f"{base_url}/share/{share_id}"

    return ShareResponse(
        success=True,
        share_count=int(image_obj.share_count or 0),
        share_url=share_url,
    )


@router.post("/publish", response_model=PublishResponse)
@limiter.limit("10/minute")
def publish_to_gallery(
    request: Request,
    publish_req: PublishRequest,
    db: DbSession,
    gallery_path: GalleryPathDep,
    _auth: GenerationAuthDep,
) -> PublishResponse:
    """Publish an image to the public share gallery."""
    image = _resolve_image_for_publish(
        db,
        gallery_path,
        publish_req.image_id,
        publish_req.path,
    )
    image_obj = cast(Any, image)
    base_url = str(request.base_url).rstrip("/")

    if image_obj.is_public and image_obj.share_id:
        return PublishResponse(
            success=True,
            share_id=str(image_obj.share_id),
            share_url=f"{base_url}/share/{image_obj.share_id}",
        )

    if not image_obj.share_id:
        image_obj.share_id = generate_share_id()
    image_obj.is_public = True
    db.commit()

    return PublishResponse(
        success=True,
        share_id=str(image_obj.share_id),
        share_url=f"{base_url}/share/{image_obj.share_id}",
    )


@router.delete("/image/{share_id}")
@limiter.limit("10/minute")
def unpublish_from_gallery(
    request: Request,
    share_id: str,
    db: DbSession,
    _auth: GenerationAuthDep,
) -> dict[str, Any]:
    """Remove an image from the public gallery (make private)."""
    image = (
        db.query(GeneratedImage)
        .filter(
            GeneratedImage.share_id == share_id,
        )
        .first()
    )

    if not image:
        raise HTTPException(status_code=404, detail="Image not found")

    image_obj = cast(Any, image)
    image_obj.is_public = False
    db.commit()

    return {"success": True, "message": "Image removed from public gallery"}


@router.delete("/comments/{comment_id}")
@limiter.limit("30/minute")
def delete_comment(
    request: Request,
    comment_id: int,
    db: DbSession,
    _auth: GenerationAuthDep,
) -> dict[str, Any]:
    """Remove a comment. Owner only: comments are public and anonymous."""
    comment = db.query(GalleryComment).filter(GalleryComment.id == comment_id).first()
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")

    image = (
        db.query(GeneratedImage)
        .filter(GeneratedImage.id == cast(Any, comment).image_id)
        .first()
    )
    if image is not None:
        image_obj = cast(Any, image)
        image_obj.comment_count = max(int(image_obj.comment_count or 0) - 1, 0)
    db.delete(comment)
    db.commit()
    logger.info("comment_deleted", comment_id=comment_id)
    return {"success": True, "message": "Comment deleted"}


@router.get("/stats")
@limiter.limit("30/minute")
def get_gallery_stats(
    request: Request,
    db: DbSession,
) -> dict[str, Any]:
    """Get community gallery statistics."""
    total_public = (
        db.query(GeneratedImage)
        .filter(GeneratedImage.is_public.is_(True))  # noqa: E712
        .count()
    )

    total_likes = (
        db.query(func.sum(GeneratedImage.like_count))
        .filter(GeneratedImage.is_public.is_(True))  # noqa: E712
        .scalar()
        or 0
    )

    total_comments = db.query(GalleryComment).count()

    total_shares = db.query(GalleryShare).count()

    # Most popular tags
    # Note: This is a simplified query; for production, consider caching
    top_images = (
        db.query(GeneratedImage)
        .filter(GeneratedImage.is_public.is_(True))  # noqa: E712
        .order_by(GeneratedImage.like_count.desc())
        .limit(10)
        .all()
    )

    return {
        "total_public_images": total_public,
        "total_likes": total_likes,
        "total_comments": total_comments,
        "total_shares": total_shares,
        "trending": [image_to_response(img) for img in top_images[:5]],
    }


# ========== Collection Models ==========


class CollectionCreate(BaseModel):
    """Request to create a collection."""

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    theme: str | None = Field(default=None, max_length=200)
    artwork_ids: list[int] = Field(default_factory=list, max_length=500)


class CollectionResponse(BaseModel):
    """Collection details response."""

    id: int
    name: str
    description: str | None
    theme: str | None
    cover_image_url: str | None
    artwork_count: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CollectionDetailResponse(CollectionResponse):
    """Collection with artworks."""

    artworks: list[dict]


# ========== Collection Endpoints ==========


@router.get("/collections", response_model=list[CollectionResponse])
@limiter.limit("60/minute")
def list_collections(
    request: Request,
    db: DbSession,
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0, ge=0),
) -> list[CollectionResponse]:
    """List all public collections."""
    collections = (
        db.query(GalleryCollection)
        .filter(GalleryCollection.is_public.is_(True))  # noqa: E712
        .order_by(GalleryCollection.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    results = []
    for coll in collections:
        coll_obj = cast(Any, coll)
        artwork_count = (
            db.query(CollectionArtwork)
            .filter(CollectionArtwork.collection_id == coll_obj.id)
            .count()
        )

        cover_url = None
        if coll_obj.cover_image:
            cover_url = f"/gallery/{coll_obj.cover_image.filename}"

        results.append(
            CollectionResponse(
                id=int(coll_obj.id),
                name=str(coll_obj.name),
                description=cast(str | None, coll_obj.description),
                theme=cast(str | None, coll_obj.theme),
                cover_image_url=cover_url,
                artwork_count=artwork_count,
                created_at=cast(datetime, coll_obj.created_at),
            )
        )

    return results


@router.post("/collections", response_model=CollectionResponse)
@limiter.limit("10/minute")
def create_collection(
    request: Request,
    collection_req: CollectionCreate,
    db: DbSession,
    _auth: GenerationAuthDep,
) -> CollectionResponse:
    """Create a new collection."""
    # Create collection
    collection = GalleryCollection(
        name=collection_req.name,
        description=collection_req.description,
        theme=collection_req.theme,
        created_by_aria=True,
    )
    db.add(collection)
    db.flush()  # Get ID
    collection_obj = cast(Any, collection)

    # Add artworks
    for i, img_id in enumerate(collection_req.artwork_ids):
        # Verify image exists
        if db.query(GeneratedImage).filter(GeneratedImage.id == img_id).first():
            artwork = CollectionArtwork(
                collection_id=collection_obj.id,
                image_id=img_id,
                position=i,
            )
            db.add(artwork)

            # Set first image as cover if not set
            if i == 0 and not collection_obj.cover_image_id:
                collection_obj.cover_image_id = img_id

    db.commit()
    db.refresh(collection)

    cover_url = None
    if collection_obj.cover_image:
        cover_url = f"/gallery/{collection_obj.cover_image.filename}"

    return CollectionResponse(
        id=int(collection_obj.id),
        name=str(collection_obj.name),
        description=cast(str | None, collection_obj.description),
        theme=cast(str | None, collection_obj.theme),
        cover_image_url=cover_url,
        artwork_count=len(collection_req.artwork_ids),
        created_at=cast(datetime, collection_obj.created_at),
    )


@router.get("/collections/{collection_id}", response_model=CollectionDetailResponse)
@limiter.limit("60/minute")
def get_collection(
    request: Request,
    collection_id: int,
    db: DbSession,
) -> CollectionDetailResponse:
    """Get collection details with artworks."""
    collection = (
        db.query(GalleryCollection)
        .filter(GalleryCollection.id == collection_id)
        .first()
    )

    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")
    collection_obj = cast(Any, collection)

    # Get artworks in order
    artworks_query = (
        db.query(CollectionArtwork)
        .filter(CollectionArtwork.collection_id == collection_id)
        .order_by(CollectionArtwork.position)
        .all()
    )

    artworks = []
    for ca in artworks_query:
        ca_obj = cast(Any, ca)
        img = cast(Any, ca_obj.image)
        artworks.append(
            {
                "id": int(img.id),
                "filename": str(img.filename),
                "image_url": f"/gallery/{img.filename}",
                "prompt": str(img.prompt),
                "mood": (
                    img.generation_params.get("mood")
                    if isinstance(img.generation_params, dict)
                    else None
                ),
                "position": int(ca_obj.position or 0),
            }
        )

    cover_url = None
    if collection_obj.cover_image:
        cover_url = f"/gallery/{collection_obj.cover_image.filename}"

    return CollectionDetailResponse(
        id=int(collection_obj.id),
        name=str(collection_obj.name),
        description=cast(str | None, collection_obj.description),
        theme=cast(str | None, collection_obj.theme),
        cover_image_url=cover_url,
        artwork_count=len(artworks),
        created_at=cast(datetime, collection_obj.created_at),
        artworks=artworks,
    )


# ========== Advanced Search ==========


class SearchFilters(BaseModel):
    """Search filter parameters."""

    query: str | None = None
    mood: str | None = None
    min_score: float | None = None
    max_score: float | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    has_likes: bool | None = None
    sort_by: str = "newest"  # newest, oldest, best, most_liked, trending


class SearchResponse(BaseModel):
    """Search results response."""

    results: list[dict]
    total: int
    filters_applied: dict


@router.post("/search", response_model=SearchResponse)
@limiter.limit("60/minute")
def advanced_search(
    request: Request,
    filters: SearchFilters,
    db: DbSession,
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
) -> SearchResponse:
    """Advanced search with multiple filters."""
    query = db.query(GeneratedImage).filter(
        GeneratedImage.is_public.is_(True)  # noqa: E712
    )

    filters_applied: dict = {}

    # Text search
    if filters.query:
        search_term = f"%{filters.query}%"
        query = query.filter(
            or_(
                GeneratedImage.prompt.ilike(search_term),
                GeneratedImage.tags.cast(String).ilike(search_term),
            )
        )
        filters_applied["query"] = filters.query

    # Mood filter (search in generation_params JSON)
    if filters.mood:
        query = query.filter(_mood_is(filters.mood))
        filters_applied["mood"] = filters.mood

    # Score filter
    if filters.min_score is not None:
        query = query.filter(GeneratedImage.final_score >= filters.min_score)
        filters_applied["min_score"] = filters.min_score

    if filters.max_score is not None:
        query = query.filter(GeneratedImage.final_score <= filters.max_score)
        filters_applied["max_score"] = filters.max_score

    # Date filter
    if filters.date_from:
        query = query.filter(GeneratedImage.created_at >= filters.date_from)
        filters_applied["date_from"] = filters.date_from.isoformat()

    if filters.date_to:
        query = query.filter(GeneratedImage.created_at <= filters.date_to)
        filters_applied["date_to"] = filters.date_to.isoformat()

    # Has likes filter
    if filters.has_likes is not None:
        if filters.has_likes:
            query = query.filter(GeneratedImage.like_count > 0)
        else:
            query = query.filter(GeneratedImage.like_count == 0)
        filters_applied["has_likes"] = filters.has_likes

    # Get total before pagination
    total = query.count()

    # Sorting
    sort_mapping: dict[str, Any] = {
        "newest": GeneratedImage.created_at.desc(),
        "oldest": GeneratedImage.created_at.asc(),
        "best": GeneratedImage.final_score.desc().nullslast(),
        "most_liked": GeneratedImage.like_count.desc(),
        "trending": GeneratedImage.view_count.desc(),  # Simple trending
    }

    order = sort_mapping.get(filters.sort_by, GeneratedImage.created_at.desc())
    query = query.order_by(order)

    # Pagination
    results = query.offset(offset).limit(limit).all()

    # Format results
    formatted = []
    for img in results:
        img_obj = cast(Any, img)
        formatted.append(
            {
                "id": int(img_obj.id),
                "filename": str(img_obj.filename),
                "image_url": f"/gallery/{img_obj.filename}",
                "prompt": str(img_obj.prompt),
                "score": img_obj.final_score,
                "like_count": int(img_obj.like_count or 0),
                "view_count": int(img_obj.view_count or 0),
                "created_at": (
                    img_obj.created_at.isoformat() if img_obj.created_at else None
                ),
            }
        )

    return SearchResponse(
        results=formatted,
        total=total,
        filters_applied=filters_applied,
    )


# ========== Trending Endpoint ==========


@router.get("/trending")
@limiter.limit("60/minute")
def get_trending(
    request: Request,
    db: DbSession,
    time_window: str = Query(default="week", pattern="^(day|week|month|all)$"),
    limit: int = Query(default=20, le=50),
) -> dict:
    """Get trending artworks based on engagement velocity."""
    # Calculate time window
    now = datetime.now(UTC)
    windows = {
        "day": timedelta(days=1),
        "week": timedelta(weeks=1),
        "month": timedelta(days=30),
        "all": timedelta(days=365 * 10),  # Effectively all time
    }
    cutoff = now - windows.get(time_window, timedelta(weeks=1))

    # Get images with recent engagement
    # Simple trending: weight recent likes more heavily
    trending_query = (
        db.query(GeneratedImage, func.count(GalleryLike.id).label("recent_likes"))
        .outerjoin(
            GalleryLike,
            and_(
                GalleryLike.image_id == GeneratedImage.id,
                GalleryLike.created_at >= cutoff,
            ),
        )
        .filter(GeneratedImage.is_public.is_(True))  # noqa: E712
        .group_by(GeneratedImage.id)
        .order_by(
            func.count(GalleryLike.id).desc(),
            GeneratedImage.view_count.desc(),
        )
        .limit(limit)
        .all()
    )

    results = []
    for img, recent_likes in trending_query:
        img_obj = cast(Any, img)
        recent_likes_count = int(recent_likes or 0)
        view_count = int(img_obj.view_count or 0)
        results.append(
            {
                "id": int(img_obj.id),
                "filename": str(img_obj.filename),
                "image_url": f"/gallery/{img_obj.filename}",
                "prompt": str(img_obj.prompt),
                "like_count": int(img_obj.like_count or 0),
                "recent_likes": recent_likes_count,
                "view_count": view_count,
                "trending_score": recent_likes_count * 2 + view_count * 0.1,
            }
        )

    return {
        "time_window": time_window,
        "trending": results,
    }
