"""POST /create, end to end with a fake painter: hang, refuse, credit, score."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from ai_artist.intelligence.picture_critic import PictureCritique
from ai_artist.web import lumira_routes
from ai_artist.web.app import app


class Painter:
    model_key = "painter-model"

    def load_model(self):
        return None

    def generate(self, **kwargs):
        return [Image.new("RGB", (16, 16), "red")]

    def clear_vram(self):
        return None


def critique(score):
    return PictureCritique(
        score=score, title="Tin Roof, Noon", wall_note="It rattled.", flaw="Mud."
    )


@pytest.fixture
def create(tmp_path, monkeypatch):
    """Run one /create to completion in an empty folder and return its record."""
    config = lumira_routes.load_config(Path("config/config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lumira_routes, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(
        lumira_routes, "_build_studio_generator", lambda *a, **k: ("fake", Painter())
    )
    save = AsyncMock(return_value=7)
    monkeypatch.setattr(lumira_routes, "_save_studio_artwork", save)
    learner = MagicMock()
    learner.suggest_model.return_value = None
    learner.suggest_parameters.side_effect = lambda params: params
    monkeypatch.setattr(
        "ai_artist.learning.adaptive_learner.get_adaptive_learner", lambda: learner
    )

    def run(seen):
        with (
            patch.object(lumira_routes, "critique_picture", return_value=seen),
            patch.object(lumira_routes, "_try_score_image", return_value=None),
            TestClient(app) as client,
        ):
            body = client.post("/api/lumira/create").json()
            assert body["success"], body
            client.portal.call(finish)
            shows = client.get("/api/lumira/exhibitions").json()
        sidecars = [
            json.loads(p.read_text()) for p in tmp_path.rglob("gallery/**/*.json")
        ]
        return body, save, learner, shows, sidecars

    return run


async def finish():
    await asyncio.gather(*lumira_routes._background_tasks, return_exceptions=True)


def test_a_kept_piece_hangs_with_its_real_title_score_and_painter(create):
    body, save, learner, shows, sidecars = create(critique(0.9))

    saved = save.await_args.kwargs
    assert saved["final_score"] == 0.9
    assert saved["model_id"] == "painter-model"
    assert saved["generation_params"]["title"] == "Tin Roof, Noon"
    assert sidecars[0]["metadata"]["title"] == "Tin Roof, Noon"
    assert sidecars[0]["metadata"]["exhibition"] == shows["current"]["title"]
    (work,) = shows["current"]["works"]
    assert (work["title"], work["note"], work["artwork_id"]) == (
        "Tin Roof, Noon",
        "It rattled.",
        "7",
    )
    critic = learner.record_critic_evaluation.call_args.kwargs["critic_analysis"]
    assert critic["overall_score"] == 0.9


def test_a_piece_weak_twice_goes_on_the_refused_wall(create):
    _, save, _, shows, sidecars = create(critique(0.2))

    save.assert_not_awaited()
    assert sidecars == []
    assert shows["current"]["works"] == []
    refused = shows["current"]["refused"]
    assert [r["reason"] for r in refused] == ["Mud.", "Mud."]
    assert all(r["image_url"].endswith(".webp") for r in refused)


def test_a_piece_nobody_looked_at_carries_no_invented_score(create):
    _, save, learner, shows, _ = create(None)

    assert save.await_args.kwargs["final_score"] is None
    learner.record_critic_evaluation.assert_not_called()
    assert len(shows["current"]["works"]) == 1


def test_the_plan_for_unpainted_work_is_not_published(create):
    _, _, _, shows, _ = create(None)

    assert "angles" not in shows["current"]
    assert shows["current"]["planned"] >= 2
