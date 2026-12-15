"""Tests for Lumira API routes."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from ai_artist.db.models import Base
from ai_artist.web.app import app
from ai_artist.web.lumira_routes import BatchCreateRequest, batch_create


@pytest.fixture
def client(tmp_path):
    """Create test client with isolated test database."""
    from ai_artist.db.session import (
        create_db_engine,
        create_session_factory,
        set_session_factory,
    )

    # Create test database with all tables
    db_path = tmp_path / "test_lumira_routes.db"
    engine = create_db_engine(db_path)
    Base.metadata.create_all(engine)

    # Override the global session factory
    test_session_factory = create_session_factory(db_path)
    set_session_factory(test_session_factory)

    # Reset in-memory slowapi storage to avoid cross-test rate-limit bleed-through
    if (
        hasattr(app.state, "limiter")
        and app.state.limiter
        and hasattr(app.state.limiter, "_storage")
    ):
        app.state.limiter._storage.storage.clear()

    from ai_artist.utils.config import WebConfig
    from ai_artist.web.dependencies import set_web_config

    set_web_config(WebConfig(dev_mode=True))

    yield TestClient(app)

    # Cleanup - reset session factory
    set_session_factory(None)


class TestLumiraState:
    """Tests for /api/lumira/state endpoint."""

    def test_get_state_returns_required_fields(self, client):
        """State endpoint should return all required fields."""
        response = client.get("/api/lumira/state")
        assert response.status_code == 200

        data = response.json()
        assert "name" in data
        assert "mood" in data
        assert "energy" in data
        assert "feeling" in data
        assert "paintings_created" in data
        assert "personality" in data

    def test_state_has_valid_mood(self, client):
        """Mood should be a valid mood string."""
        response = client.get("/api/lumira/state")
        data = response.json()

        valid_moods = [
            "contemplative",
            "chaotic",
            "melancholic",
            "energized",
            "rebellious",
            "serene",
            "restless",
            "playful",
            "introspective",
            "bold",
        ]
        assert data["mood"] in valid_moods

    def test_state_has_valid_energy(self, client):
        """Energy should be between 0 and 1."""
        response = client.get("/api/lumira/state")
        data = response.json()

        assert 0.0 <= data["energy"] <= 1.0

    def test_state_has_ocean_personality(self, client):
        """Personality should have OCEAN traits."""
        response = client.get("/api/lumira/state")
        data = response.json()

        personality = data["personality"]
        assert "openness" in personality
        assert "conscientiousness" in personality
        assert "extraversion" in personality
        assert "agreeableness" in personality
        assert "neuroticism" in personality

        # All traits should be between 0 and 1
        for trait, value in personality.items():
            assert 0.0 <= value <= 1.0, f"{trait} should be between 0 and 1"


class _FakeStudioGenerator:
    """Stand-in image generator that never hits the network or time.sleep.

    Used to keep /create and /request tests off the real Spiral poll loop
    (spiral_client.poll_run sleeps in a thread and would hang bare pytest).
    """

    node_type = "fake"
    model_name = "fake"

    def load_model(self, *args, **kwargs):
        return None

    def generate(self, *args, **kwargs):
        # No images: the background task finishes cleanly with no disk writes.
        return []

    def clear_vram(self):
        return None

    def unload(self):
        return None


@pytest.mark.slow
class TestLumiraCreate:
    """Tests for /api/lumira/create endpoint."""

    @pytest.fixture(autouse=True)
    def _mock_generation(self):
        """Patch the generator boundary so background generation can't hang."""
        with patch(
            "ai_artist.web.lumira_routes._build_studio_generator",
            return_value=("spiral", _FakeStudioGenerator()),
        ):
            yield

    def test_create_returns_success(self, client):
        """Create endpoint should return success."""
        response = client.post("/api/lumira/create")
        assert response.status_code == 200

        data = response.json()
        assert data["success"] is True

    def test_create_returns_concept_data(self, client):
        """Create should return concept data."""
        response = client.post("/api/lumira/create")
        data = response.json()

        assert "subject" in data
        assert "style" in data
        assert "prompt" in data
        assert data["subject"] is not None
        assert data["style"] is not None

    def test_create_returns_thinking(self, client):
        """Create should return thinking narrative."""
        response = client.post("/api/lumira/create")
        data = response.json()

        assert "thinking" in data
        assert data["thinking"] is not None
        assert len(data["thinking"]) > 0

    def test_create_returns_critique_history(self, client):
        """Create should return critique history."""
        response = client.post("/api/lumira/create")
        data = response.json()

        assert "critique_history" in data
        assert isinstance(data["critique_history"], list)
        assert len(data["critique_history"]) > 0

        critique = data["critique_history"][0]
        assert "critic_name" in critique
        assert "critique" in critique
        assert "approved" in critique

    def test_create_returns_reflection(self, client):
        """Create should return artistic reflection."""
        response = client.post("/api/lumira/create")
        data = response.json()

        assert "reflection" in data
        assert data["reflection"] is not None


class TestLumiraEvolve:
    """Tests for /api/lumira/evolve endpoint."""

    def test_evolve_returns_new_state(self, client):
        """Evolve should return updated state."""
        response = client.post("/api/lumira/evolve")
        assert response.status_code == 200

        data = response.json()
        assert "mood" in data
        assert "energy" in data
        assert "feeling" in data
        assert "personality" in data

    def test_evolve_updates_personality_slightly(self, client):
        """Evolve should make small personality changes."""
        # Get initial state
        initial = client.get("/api/lumira/state").json()
        initial_personality = initial["personality"]

        # Evolve multiple times
        for _ in range(5):
            client.post("/api/lumira/evolve")

        # Check personality changed (at least slightly)
        final = client.get("/api/lumira/state").json()
        final_personality = final["personality"]

        # At least one trait should have changed
        changes = [
            abs(initial_personality[k] - final_personality[k])
            for k in initial_personality
        ]
        assert any(c > 0 for c in changes), "Personality should evolve over time"


class TestLumiraStatement:
    """Tests for /api/lumira/statement endpoint."""

    def test_statement_returns_content(self, client):
        """Statement endpoint should return artist statement."""
        response = client.get("/api/lumira/statement")
        assert response.status_code == 200

        data = response.json()
        assert "statement" in data
        assert "name" in data
        assert len(data["statement"]) > 50  # Should be substantial

    def test_statement_mentions_lumira(self, client):
        """Statement should mention Lumira."""
        response = client.get("/api/lumira/statement")
        data = response.json()

        assert "Lumira" in data["statement"] or "lumira" in data["statement"].lower()


class TestLumiraPortfolio:
    """Tests for /api/lumira/portfolio endpoint."""

    def test_portfolio_returns_list(self, client):
        """Portfolio should return a list of paintings."""
        response = client.get("/api/lumira/portfolio")
        assert response.status_code == 200

        data = response.json()
        assert "count" in data
        assert "paintings" in data
        assert isinstance(data["paintings"], list)

    def test_portfolio_respects_limit(self, client):
        """Portfolio should respect limit parameter."""
        response = client.get("/api/lumira/portfolio?limit=5")
        data = response.json()

        assert len(data["paintings"]) <= 5


class TestLumiraEvolution:
    """Tests for /api/lumira/evolution endpoint."""

    def test_evolution_returns_timeline_data(self, client):
        """Evolution endpoint should return timeline data."""
        response = client.get("/api/lumira/evolution")
        assert response.status_code == 200

        data = response.json()
        assert "phases" in data
        assert "milestones" in data
        assert "style_evolution" in data
        assert "mood_distribution" in data
        assert "score_trend" in data
        assert "summary" in data

    def test_evolution_summary_has_stats(self, client):
        """Evolution summary should have statistics."""
        response = client.get("/api/lumira/evolution")
        data = response.json()

        summary = data.get("summary", {})
        assert "total_creations" in summary
        assert "unique_styles" in summary
        assert "phases_count" in summary


class TestLumiraPage:
    """Tests for /lumira HTML page."""

    def test_lumira_page_loads(self, client):
        """Lumira page should load successfully."""
        response = client.get("/lumira")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    def test_lumira_page_has_title(self, client):
        """Lumira page should have correct title."""
        response = client.get("/lumira")
        assert b"Lumira" in response.content or b"LUMIRA" in response.content

    def test_lumira_page_has_mood_orb(self, client):
        """Lumira page should have mood orb element."""
        response = client.get("/lumira")
        assert b"mood-orb" in response.content

    def test_lumira_page_has_personality_section(self, client):
        """Lumira page should have personality display."""
        response = client.get("/lumira")
        assert b"personality" in response.content.lower()

    def test_lumira_page_has_stream_of_consciousness(self, client):
        """Lumira page should have thinking stream."""
        response = client.get("/lumira")
        assert (
            b"thought-stream" in response.content
            or b"Stream of Consciousness" in response.content
        )


# ========== NEW ENDPOINT TESTS (Phase 4-5 Additions) ==========


class TestLumiraMoodInfluence:
    """Tests for /api/lumira/mood/influence endpoint."""

    def test_mood_influence_accepts_valid_moods(self, client):
        """Influence endpoint should accept valid mood types."""
        response = client.post(
            "/api/lumira/mood/influence",
            json={"influence": "energize", "intensity": 0.5},
        )
        assert response.status_code == 200

        data = response.json()
        assert "message" in data
        assert "previous_mood" in data
        assert "new_mood" in data

    def test_mood_influence_types(self, client):
        """Test all influence types work."""
        influence_types = ["energize", "calm", "inspire", "challenge"]

        for influence_type in influence_types:
            response = client.post(
                "/api/lumira/mood/influence",
                json={"influence": influence_type, "intensity": 0.3},
            )
            assert response.status_code == 200, f"Failed for {influence_type}"

    def test_mood_influence_intensity_bounds(self, client):
        """Intensity should be bounded."""
        # Test low intensity
        response = client.post(
            "/api/lumira/mood/influence",
            json={"influence": "energize", "intensity": 0.1},
        )
        assert response.status_code == 200

        # Test high intensity
        response = client.post(
            "/api/lumira/mood/influence",
            json={"influence": "calm", "intensity": 1.0},
        )
        assert response.status_code == 200


class TestLumiraMemoryDashboard:
    """Tests for /api/lumira/memory endpoint."""

    def test_memory_dashboard_returns_structure(self, client):
        """Memory dashboard should return expected structure."""
        response = client.get("/api/lumira/memory")
        assert response.status_code == 200

        data = response.json()
        assert "recent_memories" in data
        assert "patterns" in data
        assert "learned_preferences" in data
        assert "total_memories" in data

    def test_memory_dashboard_lists_are_correct_type(self, client):
        """Memory lists should be lists."""
        response = client.get("/api/lumira/memory")
        data = response.json()

        assert isinstance(data["recent_memories"], list)
        assert isinstance(data["patterns"], list)
        assert isinstance(data["learned_preferences"], dict)


class TestLumiraMoodEvolution:
    """Tests for /api/lumira/mood/evolution endpoint."""

    def test_mood_evolution_returns_history(self, client):
        """Mood evolution should return timeline data."""
        response = client.get("/api/lumira/mood/evolution")
        assert response.status_code == 200

        data = response.json()
        assert "history" in data
        assert "current_mood" in data

    def test_mood_evolution_history_is_list(self, client):
        """History should be a list."""
        response = client.get("/api/lumira/mood/evolution")
        data = response.json()

        assert isinstance(data["history"], list)


class TestLumiraImg2Img:
    """Tests for /api/lumira/img2img endpoint."""

    def test_img2img_requires_image_source(self, client):
        """Img2img should require either image_id or image_base64."""
        response = client.post(
            "/api/lumira/img2img",
            json={"prompt": "test variation"},
        )
        # Should fail without image source
        assert response.status_code in [400, 404, 422]

    def test_img2img_invalid_image_id(self, client):
        """Img2img should handle invalid image IDs gracefully."""
        response = client.post(
            "/api/lumira/img2img",
            json={"image_id": 999999, "prompt": "test"},
        )
        assert response.status_code == 404


class TestLumiraVariations:
    """Tests for /api/lumira/variations endpoint."""

    def test_variations_requires_image_id(self, client):
        """Variations endpoint should require image_id."""
        response = client.post(
            "/api/lumira/variations",
            json={"count": 2},
        )
        # Should fail without image_id
        assert response.status_code in [400, 422]

    def test_variations_invalid_image_id(self, client):
        """Variations should handle invalid image IDs."""
        response = client.post(
            "/api/lumira/variations",
            json={"image_id": 999999, "count": 2},
        )
        assert response.status_code == 404


class TestLumiraBatchCreate:
    """Tests for /api/lumira/batch-create endpoint."""

    @staticmethod
    def _reset_rate_limiter() -> None:
        if (
            hasattr(app.state, "limiter")
            and app.state.limiter
            and hasattr(app.state.limiter, "_storage")
        ):
            app.state.limiter._storage.storage.clear()

    @staticmethod
    def _request(api_key: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/lumira/batch-create",
                "headers": [(b"x-api-key", api_key.encode("utf-8"))],
                "query_string": b"",
            }
        )

    @staticmethod
    def _call_batch_create(
        request: Request, body: BatchCreateRequest, auth: str = "dev-mode"
    ):
        handler = getattr(batch_create, "__wrapped__", batch_create)
        return asyncio.run(handler(request, body, auth))

    def test_batch_create_accepts_count(self, client):
        """Batch create should accept count parameter."""
        response = client.post(
            "/api/lumira/batch-create",
            json={"count": 2},
        )
        # May succeed or fail based on generation capability
        assert response.status_code in [200, 500]

    def test_batch_create_returns_job_info(self, client):
        """Batch create should return batch info when successful."""
        response = client.post(
            "/api/lumira/batch-create",
            json={"count": 1},
        )
        if response.status_code == 200:
            data = response.json()
            assert "job_ids" in data or "message" in data

    def test_batch_create_returns_real_queue_job_ids(self, client):
        """Batch create should return the actual IDs returned by the queue."""
        mock_queue = MagicMock()
        mock_queue.is_available.return_value = True
        mock_queue.enqueue_generation.side_effect = ["rq-job-1", "rq-job-2"]

        with patch("ai_artist.queue.get_queue", return_value=mock_queue):
            response = self._call_batch_create(
                self._request("batch-test-real-ids"),
                BatchCreateRequest(count=2, theme="twilight", mood="serene"),
            )

        assert response.job_ids == ["rq-job-1", "rq-job-2"]
        assert "Queued 2 artworks" in response.message

    def test_batch_create_returns_empty_ids_when_queue_unavailable(self, client):
        """Batch create should not fabricate tracking IDs when the queue is offline."""
        mock_queue = MagicMock()
        mock_queue.is_available.return_value = False

        with patch("ai_artist.queue.get_queue", return_value=mock_queue):
            response = self._call_batch_create(
                self._request("batch-test-queue-offline"),
                BatchCreateRequest(count=2),
            )

        assert response.job_ids == []
        assert "queue is offline" in response.message.lower()

    def test_batch_create_preserves_partial_ids_on_enqueue_failure(self, client):
        """Batch create should surface already queued IDs if a later enqueue fails."""
        mock_queue = MagicMock()
        mock_queue.is_available.return_value = True
        mock_queue.enqueue_generation.side_effect = ["rq-job-1", None]

        with patch("ai_artist.queue.get_queue", return_value=mock_queue):
            response = self._call_batch_create(
                self._request("batch-test-partial-enqueue"),
                BatchCreateRequest(count=2),
            )

        assert response.job_ids == ["rq-job-1"]
        assert "could not be fully queued" in response.message.lower()


@pytest.mark.asyncio
async def test_maybe_retry_studio_piece_retries_slop(monkeypatch):
    """A slop-stuffed prompt should get one more pass; the second picture is kept."""
    from unittest.mock import AsyncMock

    from PIL import Image

    from ai_artist.web.lumira_routes import _maybe_retry_studio_piece

    first = Image.new("RGB", (8, 8), "red")
    second = Image.new("RGB", (8, 8), "blue")
    generator = MagicMock()
    generator.generate = MagicMock(return_value=[second])
    ws = MagicMock()
    ws.send_thinking_update = AsyncMock()
    ws.broadcast_inner_dialogue = AsyncMock()
    monkeypatch.setattr(
        "ai_artist.web.lumira_routes._try_score_image", lambda *a, **k: None
    )

    images, prompt, record = await _maybe_retry_studio_piece(
        generator=generator,
        images=[first],
        prompt="a forest, masterpiece, 8k, trending on artstation, ultra detailed",
        negative_prompt="",
        num_steps=4,
        guidance=1.0,
        on_progress=None,
        subject="forest",
        style="oil",
        mood="serene",
        recent_subjects=[],
        session_id="sess-1",
        session_mode="surprise",
        hypothesis="paint honestly",
        ws_manager=ws,
    )

    generator.generate.assert_called_once()
    assert images[0] is second
    assert record["iterations"] == 1
    assert record["retry_reason"] == "slop"
    assert "masterpiece" not in prompt.lower()
    ws.broadcast_inner_dialogue.assert_awaited()


@pytest.mark.asyncio
async def test_maybe_retry_studio_piece_can_be_disabled(monkeypatch):
    """LUMIRA_SESSION_RETRY=0 must not spend a second generation."""
    from PIL import Image

    from ai_artist.web.lumira_routes import _maybe_retry_studio_piece

    generator = MagicMock()
    ws = MagicMock()
    monkeypatch.setenv("LUMIRA_SESSION_RETRY", "0")
    images, prompt, record = await _maybe_retry_studio_piece(
        generator=generator,
        images=[Image.new("RGB", (4, 4), "black")],
        prompt="masterpiece, 8k, trending on artstation, ultra detailed",
        negative_prompt="",
        num_steps=4,
        guidance=1.0,
        on_progress=None,
        subject="forest",
        style="oil",
        mood="serene",
        recent_subjects=[],
        session_id="sess-2",
        session_mode="surprise",
        hypothesis="",
        ws_manager=ws,
    )
    generator.generate.assert_not_called()
    assert record["retry_reason"] == "disabled"
    assert record["iterations"] == 0
    assert "masterpiece" in prompt


@pytest.mark.asyncio
async def test_maybe_retry_keeps_first_when_retry_generate_raises(monkeypatch):
    """A failed second Spiral call must not discard the first paid picture."""
    from unittest.mock import AsyncMock

    from PIL import Image

    from ai_artist.web.lumira_routes import _maybe_retry_studio_piece

    first = Image.new("RGB", (8, 8), "red")
    generator = MagicMock()
    generator.generate = MagicMock(side_effect=RuntimeError("spiral down"))
    ws = MagicMock()
    ws.send_thinking_update = AsyncMock()
    ws.broadcast_inner_dialogue = AsyncMock()
    monkeypatch.setattr(
        "ai_artist.web.lumira_routes._try_score_image", lambda *a, **k: None
    )

    images, prompt, record = await _maybe_retry_studio_piece(
        generator=generator,
        images=[first],
        prompt="a forest, masterpiece, 8k, trending on artstation, ultra detailed",
        negative_prompt="",
        num_steps=4,
        guidance=1.0,
        on_progress=None,
        subject="forest",
        style="oil",
        mood="serene",
        recent_subjects=[],
        session_id="sess-3",
        session_mode="surprise",
        hypothesis="",
        ws_manager=ws,
    )
    assert images[0] is first
    assert record["retry_reason"] == "error"
    assert "masterpiece" in prompt


@pytest.mark.asyncio
async def test_maybe_retry_keeps_first_when_retry_scores_worse(monkeypatch):
    """If CLIP can score both, the weaker second pass is discarded."""
    from threading import get_ident
    from unittest.mock import AsyncMock

    from PIL import Image

    from ai_artist.web.lumira_routes import _maybe_retry_studio_piece

    first = Image.new("RGB", (8, 8), "red")
    second = Image.new("RGB", (8, 8), "blue")
    generator = MagicMock()
    generator.generate = MagicMock(return_value=[second])
    ws = MagicMock()
    ws.send_thinking_update = AsyncMock()
    ws.broadcast_inner_dialogue = AsyncMock()

    event_loop_thread = get_ident()

    def _score(image: Image.Image, prompt: str) -> float:
        assert get_ident() != event_loop_thread
        return 0.9 if image is first else 0.2

    monkeypatch.setattr("ai_artist.web.lumira_routes._try_score_image", _score)

    images, _prompt, record = await _maybe_retry_studio_piece(
        generator=generator,
        images=[first],
        prompt="another mountain at dusk",
        negative_prompt="",
        num_steps=4,
        guidance=1.0,
        on_progress=None,
        subject="mountain",
        style="oil",
        mood="serene",
        recent_subjects=["mountain"],
        session_id="sess-4",
        session_mode="surprise",
        hypothesis="",
        ws_manager=ws,
    )
    assert images[0] is first
    assert record["kept_score"] == 0.9
    assert record["discarded_score"] == 0.2


@pytest.mark.asyncio
async def test_maybe_retry_allow_repeat_does_not_retry_remix(monkeypatch):
    """Continuation remix of a recent subject should not spend a second pass."""
    from PIL import Image

    from ai_artist.web.lumira_routes import _maybe_retry_studio_piece

    generator = MagicMock()
    first = Image.new("RGB", (4, 4), "navy")
    monkeypatch.setattr(
        "ai_artist.web.lumira_routes._try_score_image", lambda *a, **k: 0.81
    )
    images, _prompt, record = await _maybe_retry_studio_piece(
        generator=generator,
        images=[first],
        prompt="another mountain at dusk",
        negative_prompt="",
        num_steps=4,
        guidance=1.0,
        on_progress=None,
        subject="mountain",
        style="oil",
        mood="serene",
        recent_subjects=["mountain"],
        session_id="sess-5",
        session_mode="continuation",
        hypothesis="continue the mountain thread",
        ws_manager=MagicMock(),
        allow_repeat=True,
    )
    generator.generate.assert_not_called()
    assert images[0] is first
    assert record["iterations"] == 0


def test_try_score_image_returns_none_without_clip(monkeypatch):
    """Without CLIP the curator's 0.5 placeholder must not count as a real score.

    Production (gallery build) has no CLIP. Treating the placeholder as a score
    put every piece below the keep bar and paid for a second generation.
    """
    from PIL import Image

    import ai_artist.web.lumira_routes as routes
    from ai_artist.curation.curator import ImageCurator

    monkeypatch.setattr(ImageCurator, "_load_clip", lambda self: False)
    monkeypatch.setattr(routes, "_image_curator", None)

    image = Image.new("RGB", (4, 4), "navy")
    assert routes._try_score_image(image, "a lone bare tree") is None  # nosec B101
