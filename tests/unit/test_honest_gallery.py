"""The gallery shows small pictures, real titles, true credits and no refused work."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from ai_artist.db.models import Base, GeneratedImage
from ai_artist.db.session import create_db_engine, create_session_factory
from ai_artist.gallery.manager import GalleryManager
from ai_artist.web import dependencies
from ai_artist.web.app import app

PROMPT = "a quiet harbour under heavy snow, long exposure, muted greens"


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """A gallery folder and database holding whatever rows a test adds."""
    gallery = tmp_path / "gallery"
    gallery.mkdir()
    monkeypatch.setattr(dependencies, "_gallery_manager", GalleryManager(gallery))
    monkeypatch.setattr(dependencies, "_gallery_path", str(gallery))
    db_path = tmp_path / "g.db"
    Base.metadata.create_all(create_db_engine(db_path))
    factory = create_session_factory(db_path)

    def get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    def add(name: str, sidecar: dict | None = None, **fields) -> Path:
        path = gallery / name
        Image.effect_noise((1600, 1200), 80).convert("RGB").save(path)
        if sidecar is not None:
            path.with_suffix(".json").write_text(json.dumps(sidecar))
        db = factory()
        db.add(
            GeneratedImage(
                filename=str(path),
                prompt=PROMPT,
                **{"model_id": "stabilityai/sdxl", **fields},
            )
        )
        db.commit()
        db.close()
        return path

    with patch("ai_artist.db.session.get_db", get_db):
        yield TestClient(app), add


def test_grid_gets_a_small_webp(studio):
    client, add = studio
    original = add("one.png")
    listed = client.get("/api/images").json()[0]

    assert listed["thumbnail_url"] == "/api/images/thumb/one.png"
    small = client.get(listed["thumbnail_url"])
    assert small.headers["content-type"] == "image/webp"
    assert "immutable" in small.headers["cache-control"]
    assert len(small.content) < original.stat().st_size / 5


def test_thumbnail_refuses_bad_requests(studio, tmp_path):
    client, add = studio
    add("one.png")
    Image.new("RGB", (4, 4)).save(tmp_path / "secret.png")

    assert client.get("/api/images/thumb/one.png?w=99999").status_code == 400
    assert client.get("/api/images/thumb/one.json").status_code == 400
    assert client.get("/api/images/thumb/none.png").status_code == 404
    outside = client.get("/api/images/thumb/%252e%252e/secret.png")
    assert outside.status_code == 403


def test_rejected_work_is_not_listed(studio):
    client, add = studio
    add("kept.png")
    add("weak.png", status="rejected")

    assert [i["filename"] for i in client.get("/api/images").json()] == ["kept.png"]


def test_the_mood_filter_copes_with_a_work_that_has_no_mood(studio):
    client, add = studio
    add("calm.png", {"prompt": PROMPT}, generation_params={"mood": "serene"})
    add("moodless.png", {"prompt": PROMPT})

    listed = client.get("/api/images?mood=serene").json()
    assert [i["filename"] for i in listed] == ["calm.png"]


def test_a_database_error_does_not_list_rejected_work(studio):
    client, add = studio
    add("weak.png", {"prompt": PROMPT}, status="rejected")

    with patch("ai_artist.db.session.get_db", side_effect=RuntimeError("down")):
        response = client.get("/api/images")
    assert response.status_code == 503


def test_old_rows_are_credited_from_the_sidecar(studio):
    client, add = studio
    add("old.png", sidecar={"metadata": {"model": "fal-ai/flux-2"}})

    assert client.get("/api/images").json()[0]["metadata"]["model"] == "fal-ai/flux-2"


def test_share_page_shows_title_wall_note_show_and_model(studio):
    client, add = studio
    add(
        "s.png",
        is_public=True,
        share_id="abc",
        generation_params={
            "title": "Harbour, Holding Still",
            "wall_note": "The boats are the only warm thing here.",
            "exhibition": "Small Weather",
            "model": "fal-ai/flux-2-pro",
        },
    )
    page = client.get("/share/abc").text

    assert "Harbour, Holding Still</h1>" in page
    assert "The boats are the only warm thing here." in page
    assert "From the show Small Weather" in page
    assert "Painted with flux 2 pro" in page
    assert "Title taken from" not in page
    assert "Stable Diffusion" not in page


def test_share_page_says_so_when_the_title_is_borrowed(studio):
    client, add = studio
    add("s.png", is_public=True, share_id="abc")

    assert "Title taken from the first words" in client.get("/share/abc").text


@pytest.mark.parametrize("path", ["/", "/lumira"])
def test_pages_load_no_third_party_fonts(path):
    response = TestClient(app).get(path)

    assert "/static/fonts/fonts.css" in response.text
    assert "googleapis" not in response.text
    assert "googleapis" not in response.headers["content-security-policy"]


def test_a_search_with_no_match_shows_nothing(studio):
    client, add = studio
    add("one.png", sidecar={"prompt": PROMPT})
    assert client.get("/api/images?search=volcano").json() == []


def test_picks_include_pieces_filed_as_featured(studio, tmp_path):
    client, add = studio
    (tmp_path / "gallery" / "featured").mkdir()
    add("featured/pick.png")
    add("plain.png")
    picks = client.get("/api/images?featured=true").json()
    assert [p["filename"] for p in picks] == ["pick.png"]


def test_picks_include_pieces_marked_in_the_database(studio):
    client, add = studio
    add("marked.png", is_featured=True)
    add("plain.png")
    picks = client.get("/api/images?featured=true").json()
    assert [p["filename"] for p in picks] == ["marked.png"]


def test_the_thumbnail_cache_cannot_be_read_or_copied(studio):
    client, add = studio
    add("one.png")
    client.get("/api/images/thumb/one.png")
    cached = ".thumbs/640/one.png.webp"
    assert client.get(f"/api/images/thumb/{cached}").status_code == 403
    assert client.get(f"/api/images/file/{cached}").status_code == 403


def test_a_picture_too_big_to_shrink_is_sent_whole(studio, monkeypatch):
    client, add = studio
    original = add("one.png")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    small = client.get("/api/images/thumb/one.png")
    assert small.status_code == 200
    assert small.content == original.read_bytes()


def test_deleting_a_picture_deletes_its_small_copies(tmp_path):
    from ai_artist.gallery.thumbnails import delete_thumbnails, ensure_thumbnail

    source = tmp_path / "one.png"
    Image.new("RGB", (900, 900)).save(source)
    made = [ensure_thumbnail(source, tmp_path, width) for width in (640, 1280)]
    source.unlink()
    delete_thumbnails(source, tmp_path)
    assert not any(path.exists() for path in made)


def test_the_owner_can_delete_a_work(studio, tmp_path):
    from ai_artist.web.admin import get_db
    from ai_artist.web.dependencies import require_api_key

    client, add = studio
    path = add("one.png")
    client.get("/api/images/thumb/one.png")
    factory = create_session_factory(tmp_path / "g.db")
    session = factory()
    work_id = session.query(GeneratedImage).one().id
    with patch.dict(
        app.dependency_overrides,
        {get_db: lambda: session, require_api_key: lambda: "owner"},
    ):
        gone = client.delete(f"/admin/artworks/{work_id}")
        assert gone.status_code == 200, gone.text
    session.close()
    assert not path.exists()
    assert not list((tmp_path / "gallery" / ".thumbs").rglob("*.webp"))


@pytest.mark.parametrize("name", ["refused_s_1.webp", ".thumbs/640/a.webp", "a.mp4"])
def test_only_her_kept_pictures_can_be_published(studio, tmp_path, name):
    from fastapi import HTTPException

    from ai_artist.web.gallery_routes import _resolve_image_for_publish

    gallery = tmp_path / "gallery"
    (gallery / name).parent.mkdir(parents=True, exist_ok=True)
    (gallery / name).write_bytes(b"x")
    session = create_session_factory(tmp_path / "g.db")()
    with pytest.raises(HTTPException) as refused:
        _resolve_image_for_publish(session, str(gallery), None, name)
    session.close()
    assert refused.value.status_code == 400


def test_the_credit_names_the_model_that_painted():
    from types import SimpleNamespace as NS

    from ai_artist.web.lumira_routes import _painter_name

    config = NS(model=NS(base_model="sdxl"))
    assert _painter_name(NS(model_key="nano-banana"), config) == "nano-banana"
    assert _painter_name(NS(model_name="flux"), config) == "flux"
    assert _painter_name(NS(), config) == "sdxl"
