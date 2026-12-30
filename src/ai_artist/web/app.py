"""FastAPI web gallery application with modern best practices."""

# Load environment variables from .env file
from dotenv import load_dotenv

load_dotenv()

import asyncio
import contextlib
import io
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import aiofiles
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..gallery.manager import GalleryManager
from ..gallery.thumbnails import (
    THUMB_WIDTHS,
    delete_thumbnails,
    ensure_thumbnail,
    thumb_url,
)
from ..personality.moods import normalize_mood
from ..utils.config import WebConfig
from ..utils.json_store import load_json_value, write_json_value
from ..utils.logging import get_logger
from .admin import router as admin_router
from .admin import shell_router as admin_shell_router
from .dependencies import (
    GalleryManagerDep,
    GalleryPathDep,
    get_web_config,
    require_api_key,
    set_gallery_manager,
    set_web_config,
)
from .exception_handlers import (
    general_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)
from .feedback import router as feedback_router
from .gallery_routes import router as gallery_router
from .health import router as health_router
from .helpers import (
    calculate_gallery_stats,
    calculate_gallery_stats_from_db,
    filter_by_search,
    gallery_save_dir,
    is_valid_image,
    load_image_metadata,
    resolve_within,
)
from .lumira_routes import router as lumira_router
from .metrics_routes import router as metrics_router
from .middleware import (
    PublicHttpsSchemeMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
    add_cors_middleware,
    csp_nonce_context,
)
from .prompt_routes import router as prompt_router
from .rate_limit import configure_rate_limiting, limiter
from .show_routes import router as show_router
from .websocket import ALLOWED_CLIENT_MESSAGE_TYPES
from .websocket import manager as ws_manager

# Error message constants
ERROR_INVALID_FILE_TYPE = "Invalid file type"
ERROR_IMAGE_NOT_FOUND = "Image not found"
ERROR_ACCESS_DENIED = "Access denied"
METADATA_FILE_SUFFIX = ".json"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_PIXELS = 40_000_000
ALLOWED_UPLOAD_FORMATS = {"JPEG", "PNG", "WEBP"}

# Concurrency control for image generation. Shared with lumira_routes so the
# VRAM-exhaustion bound is global across every generation entry point.
from .generation_registry import generation_semaphore as _generation_semaphore

_generation_timeout_seconds = 300  # 5 minute timeout for generation
_generation_queue_size = 0  # Track queue depth

# Background task tracking to prevent premature garbage collection
_background_tasks: set = set()

# `limiter` is imported from rate_limit.py above — a single shared Limiter
# instance used by this module, lumira_routes.py, and anywhere else that
# needs @limiter.limit(...). See rate_limit.py for the default-limits
# backstop rationale and configure_rate_limiting() for the app wiring.

logger = get_logger(__name__)


async def _read_validated_image_upload(
    image_file: StarletteUploadFile,
) -> bytes:
    """Read, validate, and normalize one admin image upload as PNG bytes."""
    if not image_file.content_type or not image_file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail=ERROR_INVALID_FILE_TYPE)

    image_data = await image_file.read(MAX_UPLOAD_BYTES + 1)
    if not image_data or len(image_data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail="Image exceeds the 20 MB upload limit"
        )

    try:
        with Image.open(io.BytesIO(image_data)) as image:
            image.verify()
        with Image.open(io.BytesIO(image_data)) as image:
            if image.format not in ALLOWED_UPLOAD_FORMATS:
                raise HTTPException(status_code=400, detail=ERROR_INVALID_FILE_TYPE)
            if image.width * image.height > MAX_UPLOAD_PIXELS:
                raise HTTPException(
                    status_code=413, detail="Image exceeds the 40 megapixel limit"
                )
            normalized = image.convert("RGB")
            output = io.BytesIO()
            normalized.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as e:
        raise HTTPException(status_code=400, detail=ERROR_INVALID_FILE_TYPE) from e


ExceptionHandler = Callable[[Request, Exception], Response | Awaitable[Response]]


class ImageMetadata(BaseModel):
    """Image metadata response model."""

    path: str
    filename: str
    prompt: str
    created_at: str
    featured: bool
    metadata: dict
    thumbnail_url: str
    full_url: str
    id: int | None = None
    share_id: str | None = None
    is_public: bool = False
    share_url: str | None = None
    like_count: int = 0


class GalleryStats(BaseModel):
    """Gallery statistics response model."""

    total_images: int
    featured_images: int
    total_prompts: int
    date_range: dict


class PromptTemplate(BaseModel):
    """Prompt template model."""

    id: str
    name: str
    prompt: str
    negative_prompt: str = ""
    width: int = 1024
    height: int = 1024
    num_inference_steps: int = 30
    guidance_scale: float = 7.5
    created_at: str
    tags: list[str] = Field(default_factory=list)


class CreateTemplateRequest(BaseModel):
    """Create template request model."""

    name: str
    prompt: str
    negative_prompt: str = ""
    width: int = 1024
    height: int = 1024
    num_inference_steps: int = 30
    guidance_scale: float = 7.5
    tags: list[str] = Field(default_factory=list)


class GenerationRequest(BaseModel):
    """Image generation request model."""

    prompt: str = Field(..., min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    width: int = Field(default=1024, ge=64, le=2048)
    height: int = Field(default=1024, ge=64, le=2048)
    num_inference_steps: int = Field(default=30, ge=1, le=150)
    guidance_scale: float = Field(default=7.5, ge=1.0, le=20.0)
    num_images: int = Field(default=1, ge=1, le=4)
    seed: int | None = None


class GenerationResponse(BaseModel):
    """Image generation response model."""

    session_id: str
    message: str
    status: str


def validate_generation_request(request: GenerationRequest) -> None:
    """Validate generation request parameters.

    Args:
        request: The generation request to validate

    Raises:
        HTTPException: If validation fails
    """
    if not request.prompt or not request.prompt.strip():
        raise HTTPException(status_code=422, detail="Prompt cannot be empty")

    if (
        request.width < 512
        or request.width > 2048
        or request.height < 512
        or request.height > 2048
    ):
        raise HTTPException(
            status_code=422, detail="Dimensions must be between 512 and 2048"
        )

    if request.width % 8 != 0 or request.height % 8 != 0:
        raise HTTPException(status_code=422, detail="Dimensions must be multiples of 8")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan - startup and shutdown events."""
    # Initialize database tables on startup
    from ..db.models import Base
    from ..db.session import create_db_engine
    from .dependencies import _gallery_manager

    db_path = Path("data/ai_artist.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_db_engine(db_path)
    # Prefer versioned Alembic migrations; fall back to create_all only when
    # migrations can't run (e.g. missing alembic.ini, or an unstamped legacy DB
    # whose tables already exist) so tests and fresh installs keep working.
    try:
        from alembic.command import upgrade as alembic_upgrade
        from alembic.config import Config

        alembic_cfg = Config("alembic.ini")
        alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
        # Keep alembic.ini's logging config away from the running server; it
        # would disable uvicorn's already-created loggers.
        alembic_cfg.attributes["configure_logger"] = False
        alembic_upgrade(alembic_cfg, "head")
        logger.info("database_migrated", db_path=str(db_path))
    except Exception as e:
        logger.warning("alembic_upgrade_failed_using_create_all", error=str(e))
        Base.metadata.create_all(engine)
    logger.info("database_initialized", db_path=str(db_path))

    # Only initialize if not already set (e.g., by tests)
    if _gallery_manager is None:
        # Startup
        gallery_path = Path("gallery")
        gallery_manager_instance = GalleryManager(gallery_path)
        set_gallery_manager(gallery_manager_instance, str(gallery_path))
        logger.info("web_gallery_started", gallery_path=str(gallery_path))

    # Try to load web config from config file or environment
    try:
        from ..utils.config import (
            ObservabilityConfig,
            load_config,
            running_on_railway,
        )

        config_path = Path("config/config.yaml")
        if config_path.exists():
            config = load_config(config_path)
            web_config = config.web
            observability_config = config.observability
        else:
            # Load from environment variables (e.g., RAILWAY_API_KEY)
            web_config = WebConfig.from_env()
            observability_config = ObservabilityConfig.from_env()

        # Env override takes precedence over file config for the dev-mode
        # toggle: an operator (or the test harness) can enable the
        # unauthenticated dev bypass via LUMIRA_DEV_MODE without editing YAML.
        import os as _os

        if (
            _os.getenv("LUMIRA_DEV_MODE", "").lower() in ("1", "true", "yes")
            and not running_on_railway()
        ):
            web_config = web_config.model_copy(update={"dev_mode": True})
        elif web_config.dev_mode and running_on_railway():
            # A config.yaml with dev_mode: true must not open prod either.
            web_config = web_config.model_copy(update={"dev_mode": False})

        set_web_config(web_config)
        logger.info(
            "web_config_loaded",
            api_keys_configured=len(web_config.api_keys) > 0,
            cors_origins=web_config.cors_origins,
        )

        # Initialize Sentry error tracking if configured
        if observability_config and observability_config.sentry_dsn:
            from ..monitoring import init_sentry

            init_sentry(
                dsn=observability_config.sentry_dsn.get_secret_value(),
                environment=observability_config.sentry_environment,
                traces_sample_rate=observability_config.sentry_traces_sample_rate,
                profiles_sample_rate=observability_config.sentry_profiles_sample_rate,
            )

    except Exception as e:
        logger.warning("web_config_load_failed", error=str(e))
        # Use default config (no auth required)
        set_web_config(WebConfig())

    # Initialize reflection scheduling for Lumira's hierarchical reflection system
    reflection_scheduler = None
    try:
        from ..personality.hierarchical_reflection import get_hierarchical_reflection
        from ..scheduling.scheduler import CreationScheduler

        reflection_system = get_hierarchical_reflection()
        reflection_scheduler = CreationScheduler()

        # Schedule daily reflection at 11 PM
        async def daily_reflection_task() -> None:
            from ..personality.enhanced_memory import EnhancedMemorySystem

            memory = EnhancedMemorySystem()
            episodes = memory.get_recent_episodes(limit=50)
            reflection_system.generate_daily_reflection(episodes=episodes)
            logger.info("daily_reflection_generated")

        reflection_scheduler.add_daily_job(
            daily_reflection_task,
            hour=23,
            minute=0,
            job_id="lumira_daily_reflection",
        )

        # Schedule weekly synthesis on Sundays at 10 PM
        async def weekly_synthesis_task() -> None:
            from ..personality.enhanced_memory import EnhancedMemorySystem

            memory = EnhancedMemorySystem()
            episodes = memory.get_recent_episodes(limit=200)
            reflection_system.generate_weekly_synthesis(episodes=episodes)
            logger.info("weekly_synthesis_generated")

        reflection_scheduler.add_weekly_job(
            weekly_synthesis_task,
            day_of_week="sun",
            hour=22,
            minute=0,
            job_id="lumira_weekly_synthesis",
        )

        # Autonomous creation stays opt-in even when provider credentials exist.
        import os as _os

        from ..scheduling.scheduler import autonomous_create_enabled

        auto_create = autonomous_create_enabled()
        try:
            auto_interval = max(
                15, int(_os.getenv("LUMIRA_AUTONOMOUS_INTERVAL_MIN", "120"))
            )
        except ValueError:
            auto_interval = 120

        if auto_create:
            from ..web import lumira_routes as _lumira_routes

            async def autonomous_web_create_task() -> None:
                await _lumira_routes.run_scheduled_autonomous_create()

            reflection_scheduler.add_interval_job(
                autonomous_web_create_task,
                minutes=auto_interval,
                job_id="lumira_autonomous_create",
            )
            _lumira_routes.configure_autonomy_scheduler(
                enabled=True,
                interval_minutes=auto_interval,
                next_run_iso=None,
            )
            logger.info(
                "autonomous_web_create_scheduled",
                interval_minutes=auto_interval,
            )
        else:
            from ..web import lumira_routes as _lumira_routes

            _lumira_routes.configure_autonomy_scheduler(enabled=False)

        reflection_scheduler.start()
        # After start, capture next run time for status API
        if auto_create:
            from ..web import lumira_routes as _lumira_routes

            for job in reflection_scheduler.list_jobs():
                if job.get("id") == "lumira_autonomous_create":
                    _lumira_routes.configure_autonomy_scheduler(
                        enabled=True,
                        interval_minutes=auto_interval,
                        next_run_iso=job.get("next_run"),
                    )
                    break

        logger.info(
            "reflection_scheduling_initialized",
            jobs=len(reflection_scheduler.list_jobs()),
            autonomous_create=auto_create,
        )
    except Exception as e:
        logger.warning("reflection_scheduling_failed", error=str(e))

    yield

    # Shutdown
    logger.info("web_gallery_shutdown")
    if reflection_scheduler:
        reflection_scheduler.shutdown()
        logger.info("reflection_scheduler_shutdown")


# OpenAPI tag metadata for organizing endpoints
tags_metadata = [
    {
        "name": "lumira",
        "description": "Lumira's personality, mood, and creation endpoints. Control the autonomous AI artist.",
    },
    {
        "name": "gallery",
        "description": "Community gallery with public sharing, likes, comments, and collections.",
    },
    {
        "name": "images",
        "description": "Direct image management - list, serve, delete, and feature images.",
    },
    {
        "name": "generation",
        "description": "Image generation endpoints with WebSocket progress updates.",
    },
    {
        "name": "templates",
        "description": "Prompt template management for saving and reusing generation settings.",
    },
    {
        "name": "prompt",
        "description": "Advanced prompt utilities - emphasis parsing, matrix expansion, style presets.",
    },
    {
        "name": "feedback",
        "description": "User feedback and adaptive learning system.",
    },
    {
        "name": "admin",
        "description": "Admin dashboard and image upload endpoints. Requires API key.",
    },
    {
        "name": "health",
        "description": "Health checks, liveness, and readiness probes for Kubernetes.",
    },
    {
        "name": "metrics",
        "description": "Prometheus metrics endpoint for monitoring.",
    },
    {
        "name": "pages",
        "description": "HTML page endpoints - gallery views, Lumira studio, and PWA assets.",
    },
]

# Initialize FastAPI app with lifespan
app = FastAPI(
    title="Lumira API",
    description="""
Lumira is an autonomous AI artist system with personality, moods, memory, and creative independence.

## Features

- **Personality System**: 10 distinct moods influencing artistic output
- **Memory**: 3-layer episodic, semantic, and working memory
- **Image Generation**: SDXL, FLUX.2, LoRA, ControlNet support
- **Gallery**: Community features with likes, comments, collections
- **Adaptive Learning**: Multi-armed bandit learning from feedback

## Authentication

Admin endpoints require an `X-API-Key` header. In development mode (no keys configured),
all endpoints are accessible.

## WebSocket

Connect to `/ws` for real-time generation progress updates.
""",
    version="2.0.0",
    lifespan=lifespan,
    openapi_tags=tags_metadata,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

# Add exception handlers
# FastAPI accepts subtype-specific handlers at runtime; cast for static typing.
app.add_exception_handler(
    StarletteHTTPException,
    cast(ExceptionHandler, http_exception_handler),
)
app.add_exception_handler(
    HTTPException,
    cast(ExceptionHandler, http_exception_handler),
)
app.add_exception_handler(
    RequestValidationError,
    cast(ExceptionHandler, validation_exception_handler),
)
app.add_exception_handler(
    Exception,
    cast(ExceptionHandler, general_exception_handler),
)

# Add middleware (added in reverse order of execution)
# CORS must be added last so it processes requests first
# Note: CORS origins from config are applied during lifespan
add_cors_middleware(app)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(PublicHttpsSchemeMiddleware)
# NOTE: no ErrorHandlingMiddleware here — it was removed as dead code. The
# app-level exception handlers registered above (exception_handlers.py +
# rate_limit.py) are resolved by Starlette's ExceptionMiddleware, which sits
# directly around the router and therefore catches every route exception
# before it can reach a BaseHTTPMiddleware's try/except further out in the
# stack. A middleware-based catch-all here would never fire.
# Single wiring point: attaches app.state.limiter, the RateLimitExceeded
# handler, and SlowAPIMiddleware (which enforces limiter.default_limits on
# routes without an explicit @limiter.limit decorator).
configure_rate_limiting(app)

# Include routers
app.include_router(health_router)
app.include_router(lumira_router)
app.include_router(prompt_router)
app.include_router(feedback_router)
app.include_router(gallery_router)
app.include_router(show_router)
app.include_router(metrics_router)
app.include_router(admin_shell_router)
app.include_router(admin_router)

# Templates directory
templates_dir = Path(__file__).parent / "templates"
templates = Jinja2Templates(
    directory=str(templates_dir), context_processors=[csp_nonce_context]
)

# Static files directory. Resolve robustly so it works both when run from
# source (repo-root/static via __file__) AND when the package is pip-installed
# (where __file__ lives in site-packages and the old 4-parents-up landed in the
# Python lib dir). CWD/static is correct in the container (WORKDIR /app). Fall
# back to an empty dir so a missing static/ can't crash startup.
_static_candidates = [
    Path("static"),
    Path(__file__).resolve().parent.parent.parent.parent / "static",
]
# Bound to a definitely-Path name: as `Path | None` every route body that
# does `static_dir / "..."` reads as an operation on None, because narrowing
# at module level does not reach into function bodies.
_resolved_static = next((c for c in _static_candidates if c.is_dir()), None)
if _resolved_static is None:
    static_dir = Path("static")
    static_dir.mkdir(parents=True, exist_ok=True)
    logger.warning("static_dir_not_found_created_empty", path=str(static_dir.resolve()))
else:
    static_dir = _resolved_static
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
_favicon_path = static_dir / "favicon.ico"


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """Serve the favicon from the well-known root path.

    Browsers request /favicon.ico on every navigation regardless of the
    <link rel="icon"> tags, so without this every page load logged a 404.
    """
    if not _favicon_path.is_file():
        return Response(status_code=404)
    return FileResponse(_favicon_path, media_type="image/x-icon")


@app.get("/", response_class=HTMLResponse, tags=["pages"])
async def root(request: Request) -> HTMLResponse:
    """Serve modern gallery homepage."""
    return templates.TemplateResponse(
        request,
        "gallery_modern.html",
        {
            "title": "Lumira | AI Art Gallery",
            # Server-rendered default so the presence line is never blank
            # before (or without) the /api/lumira/state fetch; JS refines it.
            "initial_mood": normalize_mood(None),
        },
    )


_TELEMETRY_MARKERS = (
    "energy:",
    "intensity:",
    "taste shift",
    "dreamshaper",
    "tastes learned",
)


def _work_title(prompt: str | None) -> str:
    """First clause of a prompt, used until a title is saved."""
    raw = (prompt or "").strip()
    if not raw:
        return "Untitled"
    clause = raw.split(",")[0].strip() or raw
    clause = clause[:72].strip()
    return clause[:1].upper() + clause[1:]


def _credited_model(
    filename: str | None, params: dict[str, Any], stored: str | None
) -> str:
    """The model that made a picture.

    Older rows all name the configured base model, whatever really painted them.
    The generation record or the sidecar has the true one, so those win.
    """
    nested = params.get("metadata")
    named = params.get("model") or (
        nested.get("model") if isinstance(nested, dict) else None
    )
    if not named and filename:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            sidecar = json.loads(Path(filename).with_suffix(".json").read_text())
            named = (sidecar.get("metadata") or {}).get("model")
    return str(named or stored or "")


def _model_label(model_id: str) -> str:
    """Readable model name: 'black-forest-labs/flux-1.1-pro' reads 'flux 1.1 pro'."""
    return model_id.rstrip("/").split("/")[-1].replace("-", " ").replace("_", " ")


def _visitor_text(text: str | None) -> str | None:
    """Drop console lines from a public caption."""
    if not text or not text.strip():
        return None
    lowered = text.lower()
    if any(marker in lowered for marker in _TELEMETRY_MARKERS):
        return None
    return text.strip()


@app.get("/share/{share_id}", response_class=HTMLResponse, tags=["pages"])
def share_page(
    request: Request, share_id: str, gallery_path: GalleryPathDep
) -> HTMLResponse:
    """Serve shared image page.

    Looks up the shared image and renders an OG-friendly share page.
    Falls back to a 404 page if the image is not found.
    """
    from sqlalchemy.orm import Session

    from ..db.models import GeneratedImage
    from ..db.session import get_db
    from ..intelligence.exhibitions import get_exhibition_program
    from .helpers import resolve_gallery_file_path

    db_gen = get_db()
    db: Session = next(db_gen)
    try:
        image = (
            db.query(GeneratedImage)
            .filter(
                GeneratedImage.share_id == share_id,
                GeneratedImage.is_public.is_(True),
            )
            .first()
        )
    except Exception as e:
        logger.error("share_page_error", share_id=share_id, error=str(e))
        image = None
    finally:
        db_gen.close()

    if image:
        base_url = str(request.base_url).rstrip("/")
        rel_path = resolve_gallery_file_path(image.filename, gallery_path)
        image_url = f"{base_url}/api/images/file/{rel_path}"
        share_url = f"{base_url}/share/{share_id}"
        gen_params: dict[str, Any] = cast(
            "dict[str, Any]", image.generation_params or {}
        )
        if not isinstance(gen_params, dict):
            gen_params = {}
        metadata_raw = gen_params.get("metadata")
        nested: dict = metadata_raw if isinstance(metadata_raw, dict) else {}
        soundtrack_url = (
            gen_params.get("soundtrack_url") or nested.get("soundtrack_url") or None
        )
        mood = gen_params.get("mood") or nested.get("mood")
        thinking = gen_params.get("thinking") or nested.get("thinking")
        reasoning = gen_params.get("reasoning") or nested.get("reasoning")
        curator_note = (
            gen_params.get("curator_note") or nested.get("curator_note") or None
        )
        thought_line = None
        thinking_steps: list[dict[str, str]] = []
        if isinstance(thinking, dict):
            for key in ("observe", "reflect", "decide", "express"):
                if thinking.get(key):
                    thinking_steps.append(
                        {"label": key, "text": str(thinking[key])[:280]}
                    )
            for key in ("express", "decide", "reflect", "observe"):
                if thinking.get(key):
                    thought_line = str(thinking[key])[:240]
                    break
        elif isinstance(thinking, str) and thinking.strip():
            thought_line = thinking.strip()[:240]
        if not curator_note:
            with contextlib.suppress(Exception):
                from ..personality.curator_voice import compose_curator_voice

                curator_note = compose_curator_voice(
                    mood=str(mood) if mood else None,
                    prompt=image.prompt,
                    artwork_id=Path(image.filename or "").name or None,
                    subject=nested.get("subject") or gen_params.get("subject"),
                    style=nested.get("style") or gen_params.get("style"),
                )
        saved_title = gen_params.get("title") or nested.get("title")
        display_title = str(saved_title or _work_title(image.prompt))
        wall_note = gen_params.get("wall_note") or nested.get("wall_note")
        exhibition = gen_params.get("exhibition") or nested.get("exhibition")
        mood_name = str(mood).strip() if mood else ""
        public_note = _visitor_text(curator_note)
        if public_note is None and mood_name:
            public_note = f"Painted while she was {mood_name}."
        return templates.TemplateResponse(
            request,
            "share.html",
            {
                "title": display_title,
                "display_title": display_title,
                "image_url": image_url,
                "prompt": image.prompt or "AI-generated artwork",
                "share_id": share_id,
                "base_url": base_url,
                "share_url": share_url,
                "soundtrack_url": soundtrack_url,
                "mood": mood,
                "thought_line": _visitor_text(thought_line),
                "curator_note": wall_note or public_note,
                "title_is_saved": bool(saved_title),
                "exhibition": exhibition,
                "show_number": get_exhibition_program().number_of(exhibition),
                "model_name": _model_label(
                    _credited_model(
                        image.filename, gen_params, cast("str | None", image.model_id)
                    )
                ),
                "reasoning": reasoning,
                "thinking_steps": thinking_steps,
            },
        )

    # Image not found — render a friendly 404
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "title": "Artwork Not Found",
            "status_code": 404,
            "message": "This shared artwork could not be found. It may have been removed or made private.",
        },
        status_code=404,
    )


@app.get("/lumira", response_class=HTMLResponse, tags=["pages"])
async def lumira_page(request: Request) -> HTMLResponse:
    """Serve Lumira's creative studio.

    Personality, mood, and creation interface.
    """
    return templates.TemplateResponse(
        request,
        "lumira.html",
        {"title": "Lumira | Autonomous AI Artist"},
    )


@app.get("/monitoring", response_class=HTMLResponse, tags=["pages"])
async def monitoring_page(request: Request) -> HTMLResponse:
    """Operational monitoring dashboard for Lumira."""
    return templates.TemplateResponse(
        request,
        "monitoring.html",
        {"title": "Lumira Monitoring"},
    )


@app.get("/robots.txt", response_class=PlainTextResponse, tags=["pages"])
async def robots_txt(request: Request) -> PlainTextResponse:
    """Serve robots.txt for search engine crawlers."""
    base_url = str(request.base_url).rstrip("/")
    robots_content = f"""# AI Artist Gallery robots.txt
User-agent: *
Allow: /
Disallow: /api/
Disallow: /test/

# Sitemap
Sitemap: {base_url}/sitemap.xml

# LLM / AI crawler hints
# https://llmstxt.org/
Llms-Txt: {base_url}/llms.txt
"""
    return PlainTextResponse(content=robots_content, media_type="text/plain")


@app.get(
    "/googlef30e6c575c816cfc.html", response_class=HTMLResponse, include_in_schema=False
)
async def google_site_verification() -> HTMLResponse:
    """Prove site ownership to Google Search Console. The token is public."""
    return HTMLResponse("google-site-verification: googlef30e6c575c816cfc.html")


@app.get("/llms.txt", response_class=PlainTextResponse, tags=["pages"])
async def llms_txt(request: Request) -> PlainTextResponse:
    """Machine-readable site summary for AI crawlers and assistants."""
    base_url = str(request.base_url).rstrip("/")
    content = f"""# Lumira

> Lumira is an autonomous AI artist with moods, memory, and creative independence.
> She generates artwork via diffusion models, curates with CLIP scoring, and learns from experience.

## Public pages

- [Gallery]({base_url}/): Browse Lumira's artwork collection
- [Creative Studio]({base_url}/lumira): Interactive studio — request creations, view mood, semantic search
- [Monitoring]({base_url}/monitoring): Health and WebSocket metrics dashboard
- [Privacy]({base_url}/privacy): Privacy policy and EU AI Act disclosure
- [Terms]({base_url}/terms): Terms of use for the gallery, comments and studio

## API (read-only discovery)

- `GET /health` — Liveness and readiness
- `GET /api/images` — List artwork metadata (paginated)
- `GET /api/lumira/state` — Current personality and portfolio snapshot
- `GET /api/gallery/public` — Public shared artworks

Generation endpoints require `X-API-Key` when `RAILWAY_API_KEY` is configured.

## Share links

Public artworks: `{base_url}/share/{{share_id}}`

## Source

- Repository: https://github.com/forbiddenlink/lumira
- Docs: {base_url}/privacy (policy); see GitHub README for setup
"""
    return PlainTextResponse(content=content, media_type="text/plain")


@app.get("/sitemap.xml", tags=["pages"])
async def sitemap_xml(request: Request) -> Response:
    """Serve XML sitemap for search engine indexing."""
    base_url = str(request.base_url).rstrip("/")

    from ..intelligence.exhibitions import get_exhibition_program

    program = get_exhibition_program()
    current = program.current()
    shows = "".join(f"""    <url>
        <loc>{base_url}/shows/{show.number}</loc>
        <priority>0.8</priority>
    </url>
""" for show in ([current] if current else []) + program.past())

    # Build sitemap with main pages
    sitemap_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>{base_url}/</loc>
        <changefreq>daily</changefreq>
        <priority>1.0</priority>
    </url>
    <url>
        <loc>{base_url}/lumira</loc>
        <changefreq>daily</changefreq>
        <priority>0.9</priority>
    </url>
    <url>
        <loc>{base_url}/classic</loc>
        <changefreq>weekly</changefreq>
        <priority>0.5</priority>
    </url>
    <url>
        <loc>{base_url}/privacy</loc>
        <changefreq>monthly</changefreq>
        <priority>0.4</priority>
    </url>
    <url>
        <loc>{base_url}/terms</loc>
        <changefreq>monthly</changefreq>
        <priority>0.4</priority>
    </url>
    <url>
        <loc>{base_url}/monitoring</loc>
        <changefreq>daily</changefreq>
        <priority>0.3</priority>
    </url>
{shows}</urlset>
"""
    return Response(content=sitemap_content, media_type="application/xml")


@app.get("/manifest.json", tags=["pages"])
async def manifest() -> FileResponse:
    """Serve PWA manifest file."""
    manifest_path = static_dir / "manifest.json"
    if not manifest_path.exists():
        raise HTTPException(status_code=404, detail="Manifest not found")
    return FileResponse(manifest_path, media_type="application/manifest+json")


@app.get("/service-worker.js", tags=["pages"])
async def service_worker() -> FileResponse:
    """Serve service worker for PWA."""
    sw_path = static_dir / "service-worker.js"
    if not sw_path.exists():
        raise HTTPException(status_code=404, detail="Service worker not found")
    return FileResponse(sw_path, media_type="application/javascript")


@app.get("/offline.html", response_class=HTMLResponse, tags=["pages"])
async def offline_page() -> FileResponse:
    """Serve offline fallback page."""
    offline_path = static_dir / "offline.html"
    if not offline_path.exists():
        raise HTTPException(status_code=404, detail="Offline page not found")
    return FileResponse(offline_path)


@app.get("/classic", response_class=HTMLResponse, tags=["pages"])
async def classic_gallery(request: Request) -> HTMLResponse:
    """Serve classic gallery page."""
    return templates.TemplateResponse(
        request,
        "gallery.html",
        {"title": "AI Artist Gallery - Classic"},
    )


@app.get("/api/auth-mode", tags=["health"])
async def auth_mode() -> dict[str, Any]:
    """Report whether generation requires a key, and whether it can run at all.

    Fail-closed deployments with no ``RAILWAY_API_KEY`` and no ``LUMIRA_DEV_MODE``
    refuse generation with 503 — the studio needs that signal so create doesn't
    look "alive" while silently failing.
    """
    config = get_web_config()
    has_keys = len(config.api_keys) > 0
    return {
        "auth_required": has_keys,
        "dev_mode": bool(config.dev_mode),
        "generation_available": has_keys or bool(config.dev_mode),
    }


@app.get("/api/images", response_model=list[ImageMetadata], tags=["images"])
@limiter.limit("60/minute")
def list_images(
    request: Request,
    response: Response,
    gallery_manager: GalleryManagerDep,
    gallery_path: GalleryPathDep,
    featured: bool | None = Query(None, description="Filter by featured status"),
    limit: int = Query(50, ge=1, le=500, description="Number of images to return"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    search: str | None = Query(None, description="Search in prompts"),
    sort_by: str = Query("created_at", description="Sort field: created_at or score"),
    mood: str | None = Query(None, description="Filter by creation mood"),
) -> list[ImageMetadata]:
    """List all images with metadata."""
    # Prevent caching to ensure fresh results
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

    # --- DB-first path (faster than full filesystem glob + stat per file) ---
    # Featured filter uses GeneratedImage.is_featured (and path fallback).
    try:
        from sqlalchemy import or_

        from ..db.models import GeneratedImage
        from ..db.session import get_db

        db_gen = get_db()
        db = next(db_gen)
        try:
            if sort_by == "score":
                query = db.query(GeneratedImage).order_by(
                    GeneratedImage.final_score.desc().nulls_last()
                )
            else:
                query = db.query(GeneratedImage).order_by(
                    GeneratedImage.created_at.desc()
                )
            if search:
                query = query.filter(GeneratedImage.prompt.ilike(f"%{search}%"))
            query = query.filter(
                or_(
                    GeneratedImage.status.is_(None),
                    GeneratedImage.status != "rejected",
                )
            )
            db_rows = query.all()
            in_use = bool(db_rows) or db.query(GeneratedImage.id).first() is not None
        finally:
            db_gen.close()

        # Nothing found is an answer. Only an empty table falls back to the files.
        if in_use:
            gallery_base = Path(gallery_path)
            base_url = str(request.base_url).rstrip("/")
            results: list[ImageMetadata] = []
            for row in db_rows:
                row_path = Path(row.filename)
                if not row_path.exists():
                    continue
                prompt_text = row.prompt or ""
                # Hide harness junk from the public gallery
                from ..utils.prompt_quality import is_trivial_prompt

                if is_trivial_prompt(prompt_text):
                    continue
                path_featured = "featured" in row.filename.replace("\\", "/")
                is_featured = bool(row.is_featured) or path_featured
                if featured is True and not is_featured:
                    continue
                if featured is False and is_featured:
                    continue
                try:
                    rel = row_path.relative_to(gallery_base)
                except ValueError:
                    rel = row_path
                gen_params = row.generation_params or {}
                from ..utils.metadata_helpers import enrich_generation_metadata

                enriched = enrich_generation_metadata(
                    gen_params,
                    status=str(row.status) if row.status else None,
                )
                share_id = str(row.share_id) if row.share_id else None
                is_public = bool(row.is_public)
                soundtrack_url = (
                    enriched.get("soundtrack_url")
                    or (gen_params or {}).get("soundtrack_url")
                    or None
                )
                video_url = (
                    enriched.get("video_url")
                    or (gen_params or {}).get("video_url")
                    or None
                )
                results.append(
                    ImageMetadata(
                        path=str(rel),
                        filename=row_path.name,
                        prompt=prompt_text,
                        created_at=(
                            row.created_at.isoformat() if row.created_at else ""
                        ),
                        featured=is_featured,
                        metadata={
                            **enriched,
                            "model": _credited_model(
                                row.filename, gen_params, row.model_id
                            ),
                            "final_score": row.final_score,
                            "mood": enriched.get("mood")
                            or (gen_params or {}).get("mood"),
                            "soundtrack_url": soundtrack_url,
                            "video_url": video_url,
                            "like_count": int(row.like_count or 0),
                        },
                        thumbnail_url=thumb_url(rel),
                        full_url=f"/api/images/file/{rel}",
                        id=int(row.id),
                        share_id=share_id,
                        is_public=is_public,
                        share_url=(
                            f"{base_url}/share/{share_id}"
                            if share_id and is_public
                            else None
                        ),
                        like_count=int(row.like_count or 0),
                    )
                )
            if mood:
                results = [
                    r
                    for r in results
                    if (r.metadata.get("mood") or "").lower() == mood.lower()
                ]
            total_valid = len(results)
            paginated = results[offset : offset + limit]
            logger.info(
                "images_listed_via_db",
                total=len(db_rows),
                valid=total_valid,
                returned=len(paginated),
                featured=featured,
                search=search,
            )
            return paginated
    except Exception as db_err:
        # The files cannot say which works were rejected, so do not list them.
        logger.error("db_list_images_failed", error=str(db_err))
        raise HTTPException(
            status_code=503, detail="The gallery is unavailable"
        ) from db_err
    # --- Filesystem fallback (the table is empty) ---

    # Get image paths
    image_paths = gallery_manager.list_images(featured_only=bool(featured))
    total_images = len(image_paths)

    # Filter by search term if provided
    if search:
        image_paths = filter_by_search(image_paths, search)

    # Build response with validation (before pagination to get accurate metadata)
    results = []
    for img_path in image_paths:
        # Validate image
        is_valid, reason = is_valid_image(img_path, Path(gallery_path))
        if not is_valid:
            logger.debug("skipping_invalid_image", path=str(img_path), reason=reason)
            continue

        # Load metadata
        metadata = load_image_metadata(img_path, Path(gallery_path))
        if metadata:
            results.append(ImageMetadata(**metadata))
        else:
            logger.debug("skipping_image_no_metadata", path=str(img_path))

    # Sort by created_at to ensure newest first (more reliable than file mtime)
    # Use file path timestamp as fallback for any missing created_at
    results.sort(
        key=lambda x: x.created_at if x.created_at else "1970-01-01T00:00:00",
        reverse=True,
    )

    # Apply pagination after sorting
    total_valid = len(results)
    results = results[offset : offset + limit]

    logger.info(
        "images_listed",
        total=total_images,
        valid=total_valid,
        returned=len(results),
        featured=featured,
        search=search,
    )

    return results


@app.get("/api/images/file/{file_path:path}", tags=["images"])
@limiter.limit("60/minute")
async def get_image_file(
    request: Request,
    file_path: str,
    gallery_path: GalleryPathDep,
    download: bool = False,
) -> Response:
    """Serve image file."""
    gallery_path_obj = Path(gallery_path)
    if not gallery_path_obj:
        raise HTTPException(status_code=503, detail="Gallery not initialized")

    # Validate file extension (images + Spiral multimodal assets)
    allowed_extensions = {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".mp3",
        ".mp4",
        ".wav",
        ".webm",
    }
    file_ext = Path(file_path).suffix.lower()
    if file_ext not in allowed_extensions:
        raise HTTPException(status_code=400, detail=ERROR_INVALID_FILE_TYPE)

    # Security: ensure path is within gallery. Check containment before
    # existence so a 404/403 difference cannot probe files outside it.
    try:
        full_path = resolve_within(gallery_path_obj, file_path)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=ERROR_ACCESS_DENIED) from e

    if not full_path.exists() or not full_path.is_file():
        raise HTTPException(status_code=404, detail=ERROR_IMAGE_NOT_FOUND)

    # Detect MIME type from file extension
    mime_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".mp4": "video/mp4",
        ".webm": "video/webm",
    }
    media_type = mime_types.get(file_ext, "application/octet-stream")

    # Images are immutable (filenames include timestamp/uuid) — cache aggressively
    stat = full_path.stat()
    etag = f'"{int(stat.st_mtime)}-{stat.st_size}"'
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and if_none_match == etag:
        from fastapi.responses import Response as FastAPIResponse

        return FastAPIResponse(status_code=304)

    file_response = FileResponse(full_path, media_type=media_type)
    file_response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    file_response.headers["ETag"] = etag
    if download:
        file_response.headers["Content-Disposition"] = (
            f'attachment; filename="{full_path.name}"'
        )
    return file_response


@app.get("/api/images/thumb/{file_path:path}", tags=["images"])
@limiter.limit("600/minute")
def get_image_thumbnail(
    request: Request,
    file_path: str,
    gallery_path: GalleryPathDep,
    w: int = THUMB_WIDTHS[0],
) -> Response:
    """Serve a small WebP copy of a gallery image."""
    if w not in THUMB_WIDTHS:
        raise HTTPException(status_code=400, detail="Unsupported width")
    if Path(file_path).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=400, detail=ERROR_INVALID_FILE_TYPE)
    try:
        source = resolve_within(gallery_path, file_path)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=ERROR_ACCESS_DENIED) from e
    if not source.is_file():
        raise HTTPException(status_code=404, detail=ERROR_IMAGE_NOT_FOUND)

    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    try:
        thumb = ensure_thumbnail(source, Path(gallery_path), w)
    except (OSError, Image.DecompressionBombError) as e:
        # A full disk or an odd file must not blank the wall: send the original.
        logger.warning("thumbnail_failed", path=file_path, error=str(e))
        return FileResponse(source)
    return FileResponse(thumb, media_type="image/webp", headers=headers)


@app.get("/api/stats", response_model=GalleryStats, tags=["images"])
@limiter.limit("60/minute")
async def get_stats(
    request: Request,
    gallery_manager: GalleryManagerDep,
) -> GalleryStats:
    """Get gallery statistics."""
    # Prefer DB inventory so the count matches the DB-first /api/images gallery.
    stats = calculate_gallery_stats_from_db()
    if stats is None:
        featured_images = gallery_manager.list_images(featured_only=True)
        stats = calculate_gallery_stats(gallery_manager)
        featured_count = len(featured_images)
    else:
        featured_count = stats["featured_images"]

    return GalleryStats(
        total_images=stats["total_images"],
        featured_images=featured_count,
        total_prompts=stats["total_prompts"],
        date_range=stats["date_range"],
    )


@app.delete("/api/images/{file_path:path}", tags=["images"])
@limiter.limit("60/minute")
async def delete_image(
    request: Request,
    file_path: str,
    gallery_path: GalleryPathDep,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Delete an image and its metadata."""
    gallery_path_obj = Path(gallery_path)

    # Security check: validate and resolve full paths
    try:
        full_image_path = resolve_within(gallery_path_obj, file_path)
        metadata_path = full_image_path.with_suffix(METADATA_FILE_SUFFIX)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=ERROR_ACCESS_DENIED) from e

    # Delete image file
    if full_image_path.exists():
        full_image_path.unlink()
        delete_thumbnails(full_image_path, gallery_path_obj)
        logger.info("image_deleted", path=str(file_path))
    else:
        raise HTTPException(status_code=404, detail=ERROR_IMAGE_NOT_FOUND)

    # Delete metadata file if exists
    if metadata_path.exists():
        metadata_path.unlink()

    return {"message": "Image deleted successfully", "path": file_path}


@app.put("/api/images/{file_path:path}/featured", tags=["images"])
@limiter.limit("60/minute")
async def toggle_featured(
    request: Request,
    file_path: str,
    featured: bool,
    gallery_path: GalleryPathDep,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Toggle featured status of an image."""
    gallery_path_obj = Path(gallery_path)

    # Security check
    try:
        full_image_path = resolve_within(gallery_path_obj, file_path)
        metadata_path = full_image_path.with_suffix(METADATA_FILE_SUFFIX)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=ERROR_ACCESS_DENIED) from e

    # Check image exists
    if not full_image_path.exists():
        raise HTTPException(status_code=404, detail=ERROR_IMAGE_NOT_FOUND)

    # Load or create metadata (async file I/O)
    if metadata_path.exists():
        async with aiofiles.open(metadata_path) as f:
            content = await f.read()
            metadata = json.loads(content)
    else:
        metadata = {
            "prompt": "Unknown",
            "created_at": full_image_path.stat().st_mtime,
        }

    # Update featured status in sidecar
    metadata["featured"] = featured

    # Save metadata (async file I/O)
    async with aiofiles.open(metadata_path, "w") as f:
        await f.write(json.dumps(metadata, indent=2))

    # Keep DB in sync so /api/images?featured=true and community sort work
    try:
        from ..db.models import GeneratedImage
        from ..db.session import get_db

        db_gen = get_db()
        db = next(db_gen)
        try:
            candidates = {
                str(full_image_path.resolve()),
                str(full_image_path),
                file_path,
                full_image_path.name,
            }
            row = (
                db.query(GeneratedImage)
                .filter(GeneratedImage.filename.in_(list(candidates)))
                .first()
            )
            if row is None:
                row = (
                    db.query(GeneratedImage)
                    .filter(GeneratedImage.filename.like(f"%{full_image_path.name}"))
                    .first()
                )
            if row is not None:
                row.is_featured = featured
                db.commit()
        finally:
            db_gen.close()
    except Exception as e:
        logger.warning("featured_db_sync_failed", path=str(file_path), error=str(e))

    logger.info("image_featured_toggled", path=str(file_path), featured=featured)

    return {
        "message": "Featured status updated",
        "path": file_path,
        "featured": featured,
    }


# Admin Upload Endpoints
@app.post("/api/admin/upload-image", tags=["admin"])
@limiter.limit("100/minute")
async def upload_image(
    request: Request,
    gallery_path: GalleryPathDep,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Upload a single image with optional metadata.

    Expects multipart/form-data with:
    - image: PNG/JPG file
    - metadata: Optional JSON string with prompt, model, etc.
    """
    # Parse multipart data manually since we need Depends
    form = await request.form()

    if "image" not in form:
        raise HTTPException(status_code=400, detail="No image file provided")

    image_value = form["image"]
    if not isinstance(image_value, StarletteUploadFile):
        raise HTTPException(status_code=400, detail="No image file provided")
    image_file: StarletteUploadFile = image_value

    metadata_value = form.get("metadata")
    metadata_str: str | None = (
        metadata_value if isinstance(metadata_value, str) else None
    )

    image_data = await _read_validated_image_upload(image_file)

    # Parse metadata if provided
    metadata: dict[str, Any] = {}
    if metadata_str:
        try:
            metadata = json.loads(metadata_str)
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=400, detail="Invalid metadata JSON") from e
        if not isinstance(metadata, dict):
            raise HTTPException(
                status_code=400, detail="Metadata must be a JSON object"
            )

    # Generate filename based on timestamp if not provided
    import hashlib

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    file_hash = hashlib.md5(image_data, usedforsecurity=False).hexdigest()[:8]
    filename = f"{timestamp}_{file_hash}.png"

    # Determine save path (featured or regular)
    gallery_path_obj = Path(gallery_path)
    try:
        save_dir = gallery_save_dir(gallery_path, bool(metadata.get("featured")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid upload path") from exc
    image_path = save_dir / filename

    # Save image (async file I/O)
    async with aiofiles.open(image_path, "wb") as f:
        await f.write(image_data)

    # Save metadata if provided (async file I/O)
    if metadata:
        metadata_path = image_path.with_suffix(METADATA_FILE_SUFFIX)
        async with aiofiles.open(metadata_path, "w") as f:
            await f.write(json.dumps(metadata, indent=2))

    logger.info("image_uploaded", path=str(image_path), size=len(image_data))

    return {
        "message": "Image uploaded successfully",
        "path": str(image_path.relative_to(gallery_path_obj)),
        "filename": filename,
    }


@app.post("/api/admin/upload-batch", tags=["admin"])
@limiter.limit("5/minute")
async def upload_batch(
    request: Request,
    gallery_path: GalleryPathDep,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Upload multiple images in a single request.

    Expects multipart/form-data with multiple 'images' files.
    Each image can have corresponding metadata in 'metadata_<index>' field.
    """
    form = await request.form()

    # Collect all image files
    images: list[StarletteUploadFile] = []
    for key, value in form.items():
        if key.startswith("image") and isinstance(value, StarletteUploadFile):
            images.append(value)

    if not images:
        raise HTTPException(status_code=400, detail="No images provided")

    results = []
    errors = []

    for idx, image_file in enumerate(images):
        try:
            image_data = await _read_validated_image_upload(image_file)

            # Check for corresponding metadata
            metadata: dict[str, Any] = {}
            metadata_key = f"metadata_{idx}"
            metadata_value = form.get(metadata_key)
            if isinstance(metadata_value, str):
                with contextlib.suppress(json.JSONDecodeError):
                    metadata = json.loads(metadata_value)
            if not isinstance(metadata, dict):
                errors.append({"index": idx, "error": "Metadata must be a JSON object"})
                continue

            # Generate filename
            import hashlib

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            file_hash = hashlib.md5(image_data, usedforsecurity=False).hexdigest()[:8]
            filename = f"{timestamp}_{file_hash}_{idx}.png"

            # Save paths
            gallery_path_obj = Path(gallery_path)
            try:
                save_dir = gallery_save_dir(
                    gallery_path, bool(metadata.get("featured"))
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid upload path"
                ) from exc
            image_path = save_dir / filename

            # Save image (async file I/O)
            async with aiofiles.open(image_path, "wb") as f:
                await f.write(image_data)

            # Save metadata (async file I/O)
            if metadata:
                metadata_path = image_path.with_suffix(METADATA_FILE_SUFFIX)
                async with aiofiles.open(metadata_path, "w") as f:
                    await f.write(json.dumps(metadata, indent=2))

            results.append(
                {
                    "index": idx,
                    "path": str(image_path.relative_to(gallery_path_obj)),
                    "filename": filename,
                }
            )

        except HTTPException as e:
            errors.append({"index": idx, "error": str(e.detail)})
        except Exception as e:
            logger.error("batch_upload_item_failed", index=idx, error=str(e))
            errors.append({"index": idx, "error": "Upload failed"})

    logger.info("batch_upload_completed", success=len(results), errors=len(errors))

    return {
        "message": f"Uploaded {len(results)} images",
        "success": results,
        "errors": errors,
    }


# Prompt Templates Storage
TEMPLATES_FILE = Path("config/prompt_templates.json")


def load_templates() -> list[dict]:
    """Load templates from JSON file."""
    templates = load_json_value(TEMPLATES_FILE)
    return templates if isinstance(templates, list) else []


def save_templates(templates: list[dict]) -> None:
    """Save templates to JSON file."""
    write_json_value(TEMPLATES_FILE, templates)


@app.get("/api/templates", response_model=list[PromptTemplate], tags=["templates"])
@limiter.limit("60/minute")
async def get_templates(
    request: Request,
) -> list[dict[str, Any]]:
    """Get all prompt templates."""
    templates = load_templates()
    return templates


@app.post("/api/templates", response_model=PromptTemplate, tags=["templates"])
@limiter.limit("60/minute")
async def create_template(
    request: Request,
    template_request: CreateTemplateRequest,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Create a new prompt template."""
    import uuid

    templates = load_templates()

    new_template = {
        "id": str(uuid.uuid4()),
        "name": template_request.name,
        "prompt": template_request.prompt,
        "negative_prompt": template_request.negative_prompt,
        "width": template_request.width,
        "height": template_request.height,
        "num_inference_steps": template_request.num_inference_steps,
        "guidance_scale": template_request.guidance_scale,
        "created_at": datetime.now().isoformat(),
        "tags": template_request.tags,
    }

    templates.append(new_template)
    save_templates(templates)

    logger.info(
        "template_created",
        template_id=new_template["id"],
        name=new_template["name"],
    )

    return new_template


@app.put(
    "/api/templates/{template_id}", response_model=PromptTemplate, tags=["templates"]
)
@limiter.limit("60/minute")
async def update_template(
    request: Request,
    template_id: str,
    template_request: CreateTemplateRequest,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Update an existing prompt template."""
    templates = load_templates()

    for i, t in enumerate(templates):
        if t["id"] == template_id:
            templates[i] = {
                "id": template_id,
                "name": template_request.name,
                "prompt": template_request.prompt,
                "negative_prompt": template_request.negative_prompt,
                "width": template_request.width,
                "height": template_request.height,
                "num_inference_steps": template_request.num_inference_steps,
                "guidance_scale": template_request.guidance_scale,
                "created_at": t.get("created_at", datetime.now().isoformat()),
                "tags": template_request.tags,
            }
            save_templates(templates)
            logger.info("template_updated", template_id=template_id)
            return templates[i]

    raise HTTPException(status_code=404, detail="Template not found")


@app.delete("/api/templates/{template_id}", tags=["templates"])
@limiter.limit("60/minute")
async def delete_template(
    request: Request,
    template_id: str,
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Delete a prompt template."""
    templates = load_templates()
    templates = [t for t in templates if t["id"] != template_id]
    save_templates(templates)

    logger.info("template_deleted", template_id=template_id)

    return {"message": "Template deleted", "id": template_id}


@app.post("/api/gallery/cleanup", tags=["admin"])
@limiter.limit("60/minute")
async def cleanup_gallery(
    request: Request,
    gallery_manager: GalleryManagerDep,
    dry_run: bool = Query(True, description="If true, only report without deleting"),
    _api_key: str = Depends(require_api_key),
) -> dict[str, Any]:
    """Scan and remove black/blank/invalid images from the gallery.

    Args:
        dry_run: If true (default), only report what would be deleted
    """
    stats = gallery_manager.cleanup_invalid_images(dry_run=dry_run)

    return {
        "message": "Cleanup complete" if not dry_run else "Dry run complete",
        "dry_run": dry_run,
        "stats": stats,
    }


@app.post("/api/generate", response_model=GenerationResponse, tags=["generation"])
@limiter.limit("5/minute")
async def generate_artwork(
    request: Request,
    generation_request: GenerationRequest,
    _api_key: str = Depends(require_api_key),
) -> GenerationResponse:
    """Start an artwork generation job.

    Returns a session ID that can be used to track progress via WebSocket.
    Uses a semaphore to limit concurrent generations and prevent VRAM
    exhaustion.
    Rate limited to 5 requests per minute due to expensive GPU operations.
    """
    import uuid

    from ..core.generator import ImageGenerator
    from ..curation.curator import is_black_or_blank
    from ..utils.config import load_config

    global _generation_queue_size

    # Validate request
    validate_generation_request(generation_request)

    # Generate unique session ID
    session_id = str(uuid.uuid4())

    # Start generation in background with concurrency control
    async def generate_task() -> None:
        global _generation_queue_size
        _generation_queue_size += 1

        try:
            # Acquire semaphore with timeout to prevent indefinite waiting
            try:
                async with asyncio.timeout(_generation_timeout_seconds):
                    async with _generation_semaphore:
                        await _run_generation()
            except TimeoutError:
                logger.error(
                    "generation_timeout",
                    session_id=session_id,
                    timeout_seconds=_generation_timeout_seconds,
                )
                await ws_manager.send_generation_error(
                    session_id=session_id,
                    error=(
                        f"Generation timed out after {_generation_timeout_seconds}s"
                    ),
                )
        finally:
            _generation_queue_size -= 1

    async def _run_generation() -> None:
        generator = None
        try:
            gallery_path_local = Path("gallery")
            config_path = Path("config/config.yaml")

            # Check if config exists - if not, we're in gallery-only mode
            if not config_path.exists():
                raise ValueError(
                    "Image generation is not available. This instance is "
                    "running in gallery-only mode. To enable generation, "
                    "provide a config/config.yaml file with model settings."
                )

            config = load_config(config_path)

            # Use context manager for automatic cleanup
            generator = ImageGenerator(
                model_id=config.model.base_model, device=config.model.device
            )
            generator.load_model()

            # Send progress update
            await ws_manager.broadcast(
                {
                    "type": "progress",
                    "session_id": session_id,
                    "status": "generating",
                    "message": "Model loaded, generating images...",
                }
            )

            # Generate images
            images = generator.generate(
                prompt=generation_request.prompt,
                negative_prompt=generation_request.negative_prompt,
                width=generation_request.width,
                height=generation_request.height,
                num_inference_steps=generation_request.num_inference_steps,
                guidance_scale=generation_request.guidance_scale,
                num_images=generation_request.num_images,
                seed=generation_request.seed,
            )

            # Save only valid images
            # (black/blank already filtered by generator)
            image_paths = []

            now = datetime.now()
            for i, img in enumerate(images):
                # Double-check validity before saving
                is_invalid, reason = is_black_or_blank(img)
                if is_invalid:
                    logger.warning(
                        "skipping_invalid_image_on_save",
                        session_id=session_id,
                        index=i,
                        reason=reason,
                    )
                    continue

                filename = f"{session_id}_{i}.png"
                save_path = (
                    gallery_path_local
                    / str(now.year)
                    / f"{now.month:02d}"
                    / "archive"
                    / filename
                )
                save_path.parent.mkdir(parents=True, exist_ok=True)
                img.save(save_path)
                image_paths.append(str(save_path))

                # Save metadata
                metadata_path = save_path.with_suffix(METADATA_FILE_SUFFIX)
                metadata_path.write_text(
                    json.dumps(
                        {
                            "prompt": generation_request.prompt,
                            "negative_prompt": (generation_request.negative_prompt),
                            "width": generation_request.width,
                            "height": generation_request.height,
                            "steps": generation_request.num_inference_steps,
                            "guidance_scale": (generation_request.guidance_scale),
                            "seed": generation_request.seed,
                            "created_at": now.isoformat(),
                            "session_id": session_id,
                        },
                        indent=2,
                    )
                )

            if image_paths:
                await ws_manager.send_generation_complete(
                    session_id=session_id,
                    image_paths=image_paths,
                    metadata={"prompt": generation_request.prompt},
                )
            else:
                await ws_manager.send_generation_error(
                    session_id=session_id,
                    error=(
                        "All generated images were invalid (black/blank). "
                        "Try different settings."
                    ),
                )

        except asyncio.CancelledError:
            from .generation_registry import notify_cancelled

            await notify_cancelled(session_id, ws_manager)
            raise
        except Exception as e:
            logger.error("generation_failed", session_id=session_id, error=str(e))
            await ws_manager.send_generation_error(
                session_id=session_id, error="Generation failed. Please try again."
            )
        finally:
            # Cleanup generator resources
            if generator:
                generator.unload()

    # Start background task and keep reference to prevent GC
    from .generation_registry import register as register_generation_task

    task = asyncio.create_task(generate_task())
    register_generation_task(session_id, task)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return GenerationResponse(
        session_id=session_id,
        message="Generation started. Connect to WebSocket to track progress.",
        status="started",
    )


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """WebSocket endpoint for real-time updates."""
    from .middleware import is_websocket_origin_allowed

    config = get_web_config()
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    require_origin = len(config.api_keys) > 0

    if not is_websocket_origin_allowed(
        origin,
        host,
        allowed_origins=config.cors_origins or None,
        require_origin=require_origin,
    ):
        await websocket.close(code=1008, reason="Origin not allowed")
        return

    client_id = f"client_{id(websocket)}"
    if not await ws_manager.connect(websocket, client_id):
        await websocket.close(code=1013, reason="Too many connections")
        return

    try:
        while True:
            if not ws_manager.allow_client_message(websocket):
                await websocket.close(code=1008, reason="Rate limit exceeded")
                break

            data = await websocket.receive_json()
            message_type = data.get("type")

            if message_type not in ALLOWED_CLIENT_MESSAGE_TYPES:
                await websocket.send_json(
                    {"type": "error", "error": "Unsupported message type"}
                )
                continue

            if message_type == "ping":
                await websocket.send_json({"type": "pong"})
            elif message_type == "subscribe":
                session_id = data.get("session_id")
                if session_id:
                    logger.info("client_subscribed", session_id=session_id)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error("websocket_error", error=str(e))
    finally:
        await ws_manager.disconnect(websocket, client_id)


@app.post("/api/cancel/{session_id}", tags=["generation"])
async def cancel_generation(
    session_id: str, _api_key: str = Depends(require_api_key)
) -> dict[str, Any]:
    """Cancel an in-flight image generation by session ID."""
    from .generation_registry import cancel, is_active

    if not is_active(session_id):
        raise HTTPException(
            status_code=404,
            detail="No active generation found for this session",
        )

    cancel(session_id)
    return {
        "success": True,
        "message": "Generation cancelled",
        "session_id": session_id,
    }


@app.get("/privacy", response_class=HTMLResponse, tags=["pages"])
async def privacy_page(request: Request) -> HTMLResponse:
    """Privacy policy for the Lumira web gallery and studio."""
    return templates.TemplateResponse(
        request,
        "privacy.html",
        {"title": "Privacy Policy | Lumira"},
    )


@app.get("/terms", response_class=HTMLResponse, tags=["pages"])
async def terms_page(request: Request) -> HTMLResponse:
    """Terms of use for the Lumira web gallery and studio."""
    return templates.TemplateResponse(
        request,
        "terms.html",
        {"title": "Terms of Use | Lumira"},
    )


@app.get("/health/details", tags=["health"])
async def health_details() -> dict[str, Any]:
    """Detailed health and runtime diagnostics endpoint."""
    from .dependencies import _gallery_manager

    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "gallery_initialized": _gallery_manager is not None,
        "websocket_connections": len(ws_manager.active_connections),
        "generation_queue": {
            "active": _generation_queue_size,
            "max_concurrent": 1,
            "timeout_seconds": _generation_timeout_seconds,
        },
    }


if __name__ == "__main__":
    import os

    import uvicorn

    # Use PORT environment variable if available (Railway sets this)
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")  # nosec B104
