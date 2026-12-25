"""Studio cards use her own title, wall note and a small image."""

import json

import pytest
from PIL import Image

from ai_artist.web import lumira_routes as routes


@pytest.fixture
def gallery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(routes, "_portfolio_cache", None)
    (tmp_path / "gallery").mkdir()
    return tmp_path / "gallery"


def _hang(gallery, name, saved):
    Image.new("RGB", (8, 8)).save(gallery / f"{name}.png")
    (gallery / f"{name}.json").write_text(
        json.dumps(
            {
                "prompt": "a rusted gate in long grass, late sun",
                "created_at": "2026-12-25T10:00:00",
                "metadata": saved,
            }
        )
    )


async def test_saved_title_and_note_beat_the_prompt(gallery):
    _hang(gallery, "gate", {"title": "Nobody's Gate", "wall_note": "It never shut."})

    (card,) = await routes._load_portfolio_from_gallery()

    assert card["subject"] == "Nobody's Gate"
    assert card["reflection"] == "It never shut."
    assert card["thumbnail_url"].endswith("/api/images/thumb/gate.png")


async def test_older_work_without_a_title_still_shows(gallery):
    _hang(gallery, "gate", {})

    (card,) = await routes._load_portfolio_from_gallery()

    assert card["subject"]
    assert card["thumbnail_url"]
