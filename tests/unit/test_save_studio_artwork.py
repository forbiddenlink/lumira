"""Pin the one DB insert every studio pipeline shares."""

from datetime import datetime
from pathlib import Path

import pytest

from ai_artist.db.models import Base, GeneratedImage
from ai_artist.db.session import (
    create_db_engine,
    create_session_factory,
    get_db,
    set_session_factory,
)
from ai_artist.web import lumira_routes


@pytest.fixture
def db(tmp_path):
    db_path = tmp_path / "save.db"
    Base.metadata.create_all(create_db_engine(db_path))
    set_session_factory(create_session_factory(db_path))
    yield
    set_session_factory(None)


async def _save(**overrides):
    kwargs = {
        "save_path": Path("gallery/2026/12/15/archive/x.png"),
        "prompt": "a quiet harbor",
        "negative_prompt": "blurry",
        "model_id": "spiral-model",
        "generation_params": {"mood": "serene", "steps": 30},
        "final_score": 0.61,
        "tags": ["serene", "harbor", "ink"],
        "created_at": datetime(2026, 12, 15, 9, 0),
    }
    kwargs.update(overrides)
    return await lumira_routes._save_studio_artwork(**kwargs)


async def test_inserts_curated_row_with_score(db):
    row_id = await _save()
    assert row_id is not None
    session = next(get_db())
    try:
        row = session.get(GeneratedImage, row_id)
        assert row.filename == "gallery/2026/12/15/archive/x.png"
        assert row.prompt == "a quiet harbor"
        assert row.negative_prompt == "blurry"
        assert row.status == "curated"
        assert row.model_id == "spiral-model"
        assert row.generation_params == {"mood": "serene", "steps": 30}
        assert row.tags == ["serene", "harbor", "ink"]
        assert row.final_score == 0.61
        assert row.created_at == datetime(2026, 12, 15, 9, 0)
    finally:
        session.close()


async def test_a_piece_nobody_scored_has_no_score(db):
    row_id = await _save(final_score=None)
    session = next(get_db())
    try:
        assert session.get(GeneratedImage, row_id).final_score is None
    finally:
        session.close()


async def test_insert_failure_is_logged_not_raised(db, monkeypatch):
    def boom():
        raise RuntimeError("database down")

    monkeypatch.setattr("ai_artist.db.session.get_session_factory", boom)
    assert await _save() is None


def test_every_studio_save_records_mood_for_the_gallery_filter():
    """Both gallery mood filters read generation_params["mood"]; a caller that
    leaves it out makes its pieces invisible to ?mood=."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(lumira_routes))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "_save_studio_artwork"
    ]
    assert len(calls) == 3
    for call in calls:
        params = next(k.value for k in call.keywords if k.arg == "generation_params")
        keys = {k.value for k in params.keys if isinstance(k, ast.Constant)}
        assert "mood" in keys, f"call at line {call.lineno} omits mood"
