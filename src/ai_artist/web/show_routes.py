"""Public pages for her exhibitions: one page per show, and a feed of them all."""

from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from ..intelligence.exhibitions import Exhibition, get_exhibition_program
from .middleware import csp_nonce_context

router = APIRouter(tags=["pages"])
templates = Jinja2Templates(
    directory=str(Path(__file__).parent / "templates"),
    context_processors=[csp_nonce_context],
)

FEED_LENGTH = 50


class _Entry(NamedTuple):
    """One line in the feed: a show opening, a picture going up, a show closing."""

    when: datetime
    anchor: str
    title: str
    text: str
    url: str
    image_url: str = ""


def _absolute(base_url: str, url: str) -> str:
    return f"{base_url}{url}" if url.startswith("/") else url


def _entries(show: Exhibition, base_url: str) -> list[_Entry]:
    page = f"{base_url}/shows/{show.number}"
    entries = [
        _Entry(
            show.opened_at,
            "opened",
            f"Now showing: {show.title}",
            show.wall_text or show.premise,
            page,
        )
    ]
    entries += [
        _Entry(
            work.hung_at,
            f"work-{position}",
            work.title or "Untitled",
            work.note,
            page,
            _absolute(base_url, work.image_url),
        )
        for position, work in enumerate(show.works, start=1)
    ]
    if show.closed_at:
        entries.append(
            _Entry(
                show.closed_at,
                "closed",
                f"Closed: {show.title}",
                show.closing_note,
                page,
            )
        )
    return entries


@router.get("/shows/{number}", response_class=HTMLResponse)
def show_page(request: Request, number: int) -> HTMLResponse:
    """One exhibition, open or closed, on a page that can be linked to."""
    program = get_exhibition_program()
    show = program.show(number)
    if show is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "title": "Exhibition Not Found",
                "status_code": 404,
                "message": "Lumira has not had a show with this number.",
            },
            status_code=404,
        )
    base_url = str(request.base_url).rstrip("/")
    return templates.TemplateResponse(
        request,
        "show.html",
        {
            "show": show,
            "page_url": f"{base_url}/shows/{number}",
            "cover_url": (
                _absolute(base_url, show.works[0].image_url) if show.works else None
            ),
            "earlier": program.show(number - 1),
            "later": program.show(number + 1),
        },
    )


@router.get("/feed.xml")
def feed(request: Request) -> Response:
    """Atom feed: shows opening, pictures going up, shows closing."""
    program = get_exhibition_program()
    base_url = str(request.base_url).rstrip("/")
    current = program.current()
    shows = ([current] if current else []) + program.past()
    entries = sorted(
        (entry for show in shows for entry in _entries(show, base_url)),
        key=lambda entry: entry.when,
        reverse=True,
    )[:FEED_LENGTH]
    return templates.TemplateResponse(
        request,
        "feed.xml",
        {"base_url": base_url, "entries": entries},
        media_type="application/atom+xml",
    )
