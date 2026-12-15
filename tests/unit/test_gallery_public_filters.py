"""Filters on GET /api/gallery/public must work on SQLite, the production DB."""

import pytest
from fastapi.testclient import TestClient

from ai_artist.db.models import Base, GeneratedImage
from ai_artist.db.session import (
    create_db_engine,
    create_session_factory,
    get_db,
    set_session_factory,
)
from ai_artist.web.app import app


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "filters.db"
    Base.metadata.create_all(create_db_engine(db_path))
    set_session_factory(create_session_factory(db_path))
    db = next(get_db())
    try:
        for name, mood, tags in [
            ("a.png", "serene", ["abstract", "ocean"]),
            ("b.png", "chaotic", ["portrait"]),
            ("c.png", "serene", ["abstractionist"]),
        ]:
            db.add(
                GeneratedImage(
                    filename=name,
                    prompt=f"prompt {name}",
                    model_id="m",
                    generation_params={"mood": mood},
                    tags=tags,
                    is_public=True,
                )
            )
        db.commit()
    finally:
        db.close()
    yield TestClient(app)
    set_session_factory(None)


def _names(response) -> set[str]:
    assert response.status_code == 200, response.text
    return {img["filename"].rsplit("/", 1)[-1] for img in response.json()["images"]}


def test_mood_filter(client):
    assert _names(client.get("/api/gallery/public?mood=serene")) == {"a.png", "c.png"}


def test_mood_filter_no_match(client):
    assert _names(client.get("/api/gallery/public?mood=bold")) == set()


def test_tag_filter_matches_whole_tag(client):
    assert _names(client.get("/api/gallery/public?tag=abstract")) == {"a.png"}


def test_unfiltered_lists_all_public(client):
    assert _names(client.get("/api/gallery/public")) == {"a.png", "b.png", "c.png"}


def test_search_param_matches_whole_tag(client):
    assert _names(client.get("/api/gallery/public?search=portrait")) == {"b.png"}
    # Second element of a multi-tag array: JSON .contains missed this on SQLite.
    assert _names(client.get("/api/gallery/public?search=ocean")) == {"a.png"}


def test_tag_with_like_wildcards_is_literal(client):
    assert _names(client.get("/api/gallery/public?tag=abs%25")) == set()


def test_search_endpoint_mood_filter(client):
    response = client.post("/api/gallery/search", json={"mood": "chaotic"})
    assert response.status_code == 200, response.text
    names = {i["filename"].rsplit("/", 1)[-1] for i in response.json()["results"]}
    assert names == {"b.png"}
